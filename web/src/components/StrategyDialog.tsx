/**
 * 条件策略：全局 / 平台 / 单个模型 的「默认组合 + 条件规则」。
 *
 * 一条规则 = 对手档位 + 比较方式 + 折扣阈值 → 策略组合（基准 × 动作 × 幅度）。
 * 规则按从上到下判断，第一条命中生效；都没命中用默认组合。
 * 作用域优先级：模型 > 平台 > 全局（某一层单独设置后不再继承上级）。
 */
import { useCallback, useEffect, useState } from "react"
import { Loader2, Plus, Trash2, TriangleAlert } from "lucide-react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { api } from "@/lib/api"
import {
  ACTION_OPTIONS,
  MARKET_OPTIONS,
  METRIC_OPTIONS,
  OP_OPTIONS,
  TARGET_OPTIONS,
  UNIT_OPTIONS,
  comboLabel,
  describeCondition,
  findConflicts,
  thenLabel,
} from "@/lib/strategy"
import type {
  RuleMarket,
  RuleMetric,
  RuleOp,
  StrategyAction,
  StrategyCombo,
  StrategyRule,
  StrategySettings,
  StrategyTarget,
  StrategyUnit,
} from "@/types"

type Scope = "global" | "upstream" | "model"

interface RuleDraft {
  id: string
  market: RuleMarket
  metric: RuleMetric
  op: RuleOp
  value: string
  min: string
  max: string
  target: StrategyTarget
  action: StrategyAction
  unit: StrategyUnit
}

const SOURCE_TEXT: Record<string, string> = {
  model: "本模型",
  upstream: "平台",
  global: "全局",
}

function newId(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2)}`
}

function toCombo(c: { strategy_target: StrategyTarget; strategy_action: StrategyAction; strategy_unit: StrategyUnit }): StrategyCombo {
  return {
    strategy_target: c.strategy_target,
    strategy_action: c.strategy_action,
    strategy_unit: c.strategy_unit,
  }
}

function draftOf(rule: StrategyRule): RuleDraft {
  return {
    id: rule.id || newId(),
    market: rule.when.market,
    metric: rule.when.metric === "count" ? "count" : "pct",
    op: rule.when.op,
    value: rule.when.value !== undefined ? String(rule.when.value) : "",
    min: rule.when.min !== undefined ? String(rule.when.min) : "",
    max: rule.when.max !== undefined ? String(rule.when.max) : "",
    target: rule.then.target,
    action: rule.then.action,
    unit: rule.then.unit,
  }
}

function emptyDraft(): RuleDraft {
  return {
    id: newId(),
    market: "low",
    metric: "pct",
    op: "gte",
    value: "89.9",
    min: "85",
    max: "90",
    target: "low",
    action: "match",
    unit: "pct",
  }
}

function parseNumber(text: string): number | null {
  const t = text.trim()
  if (!t) return null
  const n = Number(t)
  if (!Number.isFinite(n) || n < 50 || n > 99.9) return null
  return Math.round(n * 10) / 10
}

function parseCount(text: string): number | null {
  const t = text.trim()
  if (!t) return null
  const n = Number(t)
  if (!Number.isFinite(n) || !Number.isInteger(n) || n < 0 || n > 10000000) return null
  return n
}

function validateDraft(d: RuleDraft): { rule: StrategyRule | null; error: string } {
  const isCount = d.metric === "count"
  const parse = isCount ? parseCount : parseNumber
  if (d.op === "between") {
    const lo = parse(d.min)
    const hi = parse(d.max)
    if (lo === null || hi === null) {
      return {
        rule: null,
        error: isCount
          ? "区间上下限都要填 0 以上的整数（个）"
          : "区间上下限都要填 50 ~ 99.9 之间的数字（折扣 %）",
      }
    }
    if (lo > hi) return { rule: null, error: "区间下限不能大于上限" }
    return {
      rule: {
        id: d.id,
        when: {
          market: d.market,
          ...(isCount ? { metric: "count" as const } : {}),
          op: d.op,
          min: lo,
          max: hi,
        },
        then: { target: d.target, action: d.action, unit: d.unit },
      },
      error: "",
    }
  }
  const value = parse(d.value)
  if (value === null) {
    return {
      rule: null,
      error: isCount
        ? "比较值要填 0 以上的整数（个）"
        : "比较值要填 50 ~ 99.9 之间的数字（折扣 %）",
    }
  }
  return {
    rule: {
      id: d.id,
      when: {
        market: d.market,
        ...(isCount ? { metric: "count" as const } : {}),
        op: d.op,
        value,
      },
      then: { target: d.target, action: d.action, unit: d.unit },
    },
    error: "",
  }
}

function ComboSelects({
  combo,
  onChange,
  disabled,
}: {
  combo: StrategyCombo
  onChange?: (next: StrategyCombo) => void
  disabled?: boolean
}) {
  const cls = "h-6 rounded-sm border border-input bg-background px-1 text-[11px] disabled:opacity-60"
  return (
    <span className="inline-flex flex-wrap items-center gap-1">
      <select
        aria-label="基准档位"
        className={cls}
        disabled={disabled}
        value={combo.strategy_target}
        onChange={(e) =>
          onChange?.({ ...combo, strategy_target: e.target.value as StrategyTarget })
        }
      >
        {TARGET_OPTIONS.map((o) => (
          <option key={o.value} value={o.value}>{o.label}</option>
        ))}
      </select>
      <select
        aria-label="动作"
        className={cls}
        disabled={disabled}
        value={combo.strategy_action}
        onChange={(e) =>
          onChange?.({ ...combo, strategy_action: e.target.value as StrategyAction })
        }
      >
        {ACTION_OPTIONS.map((o) => (
          <option key={o.value} value={o.value}>{o.label}</option>
        ))}
      </select>
      <select
        aria-label="幅度"
        className={cls}
        disabled={disabled}
        value={combo.strategy_unit}
        onChange={(e) =>
          onChange?.({ ...combo, strategy_unit: e.target.value as StrategyUnit })
        }
      >
        {UNIT_OPTIONS.map((o) => (
          <option key={o.value} value={o.value}>{o.label}</option>
        ))}
      </select>
    </span>
  )
}

export function StrategyDialog({
  open,
  onOpenChange,
  platform = "",
  onSaved,
}: {
  open: boolean
  onOpenChange: (v: boolean) => void
  /** 当前选中的平台（"" = 全部）；打开时预选它 */
  platform?: string
  onSaved?: () => void | Promise<void>
}) {
  const [settings, setSettings] = useState<StrategySettings | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState("")
  const [saving, setSaving] = useState(false)
  const [scope, setScope] = useState<Scope>("global")
  const [slug, setSlug] = useState("")
  const [model, setModel] = useState("")
  // 当前作用域的编辑态
  const [ownCombo, setOwnCombo] = useState(true)
  const [combo, setCombo] = useState<StrategyCombo>({
    strategy_target: "ref",
    strategy_action: "match",
    strategy_unit: "pct",
  })
  const [ownRules, setOwnRules] = useState(true)
  const [drafts, setDrafts] = useState<RuleDraft[]>([])

  const load = useCallback(async () => {
    setLoading(true)
    setError("")
    try {
      const data = await api.strategySettings()
      setSettings(data)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (!open) return
    void load()
  }, [open, load])

  // 打开时预选作用域：选了平台先看平台，否则看全局
  useEffect(() => {
    if (!open) return
    if (platform) {
      setScope("upstream")
      setSlug(platform)
    } else {
      setScope("global")
    }
  }, [open, platform])

  // 当前作用域的生效条目
  const upEntry = settings?.upstreams?.[slug] ?? null
  const modelEntry = settings?.models?.[model] ?? null

  const seed = useCallback(() => {
    if (!settings) return
    if (scope === "global") {
      setOwnCombo(true)
      setCombo(toCombo(settings.global.combo))
      setOwnRules(true)
      setDrafts(settings.global.rules.map(draftOf))
      return
    }
    const entry = scope === "upstream" ? settings.upstreams?.[slug] : settings.models?.[model]
    if (!entry) {
      setOwnCombo(false)
      setCombo(toCombo(scope === "upstream" ? settings.global.combo : settings.global.combo))
      setOwnRules(false)
      setDrafts([])
      return
    }
    setOwnCombo(!!entry.ownCombo)
    setCombo(toCombo(entry.ownCombo && entry.combo ? entry.combo : entry.parentCombo))
    setOwnRules(!!entry.ownRules)
    setDrafts((entry.ownRules && entry.rules ? entry.rules : entry.effectiveRules).map(draftOf))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settings, scope, slug, model])

  useEffect(() => {
    if (settings) seed()
  }, [settings, seed])

  // 首次打开数据还没到时，给平台/模型列表选一个默认值
  useEffect(() => {
    if (!settings) return
    if (scope === "upstream" && !settings.upstreams?.[slug]) {
      const first = platform && settings.upstreams?.[platform]
        ? platform
        : (settings.knownUpstreams?.[0] ?? "")
      if (first) setSlug(first)
    }
    if (scope === "model" && !settings.models?.[model]) {
      const first = settings.knownModels?.[0] ?? ""
      if (first) setModel(first)
    }
  }, [settings, scope, slug, model, platform])

  const parsed = drafts.map(validateDraft)
  const invalid = parsed.find((p) => p.error)
  const validRules = parsed.map((p) => p.rule).filter((r): r is StrategyRule => !!r)
  const conflicts = findConflicts(validRules)
  const currentEffective = scope === "global"
    ? settings?.global.conflicts ?? []
    : (scope === "upstream" ? upEntry?.conflicts : modelEntry?.conflicts) ?? []

  const addRule = () => setDrafts((prev) => [...prev, emptyDraft()])

  const patchDraft = (id: string, patch: Partial<RuleDraft>) => {
    setDrafts((prev) => prev.map((d) => (d.id === id ? { ...d, ...patch } : d)))
  }

  const move = (index: number, delta: number) => {
    setDrafts((prev) => {
      const next = [...prev]
      const target = index + delta
      if (target < 0 || target >= next.length) return prev
      const [item] = next.splice(index, 1)
      next.splice(target, 0, item)
      return next
    })
  }

  const removeRule = (id: string) => setDrafts((prev) => prev.filter((d) => d.id !== id))

  const save = async () => {
    if (!settings || invalid) return
    setSaving(true)
    try {
      const payload: Parameters<typeof api.saveStrategyScope>[0] =
        scope === "global"
          ? {
              scope: "global",
              combo: {
                target: combo.strategy_target,
                action: combo.strategy_action,
                unit: combo.strategy_unit,
              },
              rules: validRules,
            }
          : scope === "upstream"
            ? {
                scope: "upstream",
                slug,
                ...(ownCombo || ownRules
                  ? {
                      combo: ownCombo
                        ? {
                            target: combo.strategy_target,
                            action: combo.strategy_action,
                            unit: combo.strategy_unit,
                          }
                        : null,
                      rules: ownRules ? validRules : null,
                    }
                  : { inherit: true }),
              }
            : {
                scope: "model",
                model,
                ...(ownCombo || ownRules
                  ? {
                      combo: ownCombo
                        ? {
                            target: combo.strategy_target,
                            action: combo.strategy_action,
                            unit: combo.strategy_unit,
                          }
                        : null,
                      rules: ownRules ? validRules : null,
                    }
                  : { inherit: true }),
              }
      const out = await api.saveStrategyScope(payload)
      setSettings(out.settings)
      toast.success(scope === "global"
        ? "全局策略已保存"
        : (scope === "upstream" ? `平台 ${slug} 的策略已保存` : `模型 ${model} 的策略已保存`), {
        description: "下一拍决策生效；手动价不会被解锁",
      })
      await onSaved?.()
    } catch (e) {
      toast.error("保存失败", { description: (e as Error).message })
    } finally {
      setSaving(false)
    }
  }

  const inheritAll = async () => {
    if (scope === "global" || !settings) return
    setSaving(true)
    try {
      const payload = scope === "upstream"
        ? { scope: "upstream" as const, slug, inherit: true }
        : { scope: "model" as const, model, inherit: true }
      const out = await api.saveStrategyScope(payload)
      setSettings(out.settings)
      toast.success("已恢复跟随上级")
      await onSaved?.()
    } catch (e) {
      toast.error("操作失败", { description: (e as Error).message })
    } finally {
      setSaving(false)
    }
  }

  const entry = scope === "upstream" ? upEntry : scope === "model" ? modelEntry : null
  const parentLabel = scope === "upstream"
    ? comboLabel(settings?.global.combo ?? combo)
    : (entry ? comboLabel((entry as { parentCombo: StrategyCombo }).parentCombo) : "")

  const targetCombo = scope === "global"
    ? (settings ? toCombo(settings.global.combo) : combo)
    : ownCombo
      ? combo
      : (entry?.parentCombo ?? combo)
  const rulesSourceLabel = entry
    ? (entry.rulesSource === "model" ? "本模型" : entry.rulesSource === "upstream" ? "平台" : "全局")
    : "全局"

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-3xl">
        <DialogHeader>
          <DialogTitle className="text-[14px] font-semibold">条件策略</DialogTitle>
          <DialogDescription className="text-[11px]">
            折扣口径（pctOff）：数值越大越便宜。规则按从上到下判断，<b>第一条命中生效</b>；
            都没命中用<b>默认组合</b>。作用域：模型 &gt; 平台 &gt; 全局。
          </DialogDescription>
        </DialogHeader>

        {loading && !settings && (
          <div className="flex items-center gap-2 py-8 text-xs text-muted-foreground">
            <Loader2 className="h-3 w-3 animate-spin" />
            读取策略设置…
          </div>
        )}
        {error && !settings && (
          <div className="flex flex-wrap items-center gap-2 rounded-md border border-destructive/50 p-3 text-xs text-destructive">
            读取失败：{error}
            <Button size="sm" variant="outline" className="h-6 px-2 text-[11px]" onClick={() => void load()}>
              重试
            </Button>
          </div>
        )}

        {settings && (
          <div className="space-y-3">
            {/* 作用域选择 */}
            <div className="flex flex-wrap items-center gap-2">
              <div className="flex overflow-hidden rounded-sm border border-border" role="tablist" aria-label="策略作用域">
                {([
                  ["global", "全局"],
                  ["upstream", "平台"],
                  ["model", "模型"],
                ] as const).map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    role="tab"
                    aria-selected={scope === key}
                    onClick={() => setScope(key)}
                    className={`px-2.5 py-1 text-[11px] ${scope === key ? "bg-accent text-foreground" : "text-muted-foreground hover:text-foreground"}`}
                  >
                    {label}
                  </button>
                ))}
              </div>
              {scope === "upstream" && (
                <select
                  aria-label="选择平台"
                  value={slug}
                  onChange={(e) => setSlug(e.target.value)}
                  className="h-7 rounded-sm border border-input bg-background px-1.5 text-[11px]"
                >
                  {settings.knownUpstreams.map((s) => (
                    <option key={s} value={s}>{s}</option>
                  ))}
                </select>
              )}
              {scope === "model" && (
                <select
                  aria-label="选择模型"
                  value={model}
                  onChange={(e) => setModel(e.target.value)}
                  className="h-7 max-w-[260px] rounded-sm border border-input bg-background px-1.5 text-[11px]"
                >
                  {settings.knownModels.map((m) => (
                    <option key={m} value={m}>{m}</option>
                  ))}
                </select>
              )}
              {scope !== "global" && entry && (entry.ownCombo || entry.ownRules) && (
                <Button
                  size="sm"
                  variant="ghost"
                  className="h-6 px-2 text-[11px]"
                  disabled={saving}
                  onClick={() => void inheritAll()}
                >
                  恢复跟随上级
                </Button>
              )}
            </div>

            {/* 默认组合 */}
            <section className="rounded-md border border-border p-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs font-medium">默认组合</span>
                <span className="text-[10px] text-muted-foreground">
                  没有规则命中时用它
                </span>
                {scope !== "global" && (
                  <label className="ml-auto flex cursor-pointer items-center gap-1 text-[11px]">
                    <input
                      type="checkbox"
                      checked={ownCombo}
                      onChange={(e) => {
                        const on = e.target.checked
                        setOwnCombo(on)
                        if (on) setCombo(entry?.combo ? toCombo(entry.combo) : (entry?.parentCombo ?? combo))
                        else if (entry?.parentCombo) setCombo(toCombo(entry.parentCombo))
                      }}
                      aria-label="单独设置默认组合"
                    />
                    单独设置（不继承上级）
                  </label>
                )}
              </div>
              <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px]">
                {scope !== "global" && !ownCombo ? (
                  <>
                    <ComboSelects combo={targetCombo} disabled />
                    <span className="text-muted-foreground">继承上级：{parentLabel}</span>
                  </>
                ) : (
                  <>
                    <ComboSelects combo={combo} onChange={setCombo} />
                    <span className="text-muted-foreground">= {comboLabel(combo)}</span>
                  </>
                )}
              </div>
              <div className="mt-2 flex flex-wrap gap-x-3 gap-y-0.5 text-[10px] text-muted-foreground">
                {TARGET_OPTIONS.map((o) => <span key={o.value}><b className="text-foreground">{o.label}</b>：{o.hint}</span>)}
              </div>
              <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[10px] text-muted-foreground">
                {ACTION_OPTIONS.map((o) => <span key={o.value}><b className="text-foreground">{o.label}</b>：{o.hint}</span>)}
              </div>
            </section>

            {/* 条件规则 */}
            <section className="rounded-md border border-border p-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs font-medium">条件规则</span>
                <span className="text-[10px] text-muted-foreground">
                  条件看对手某个档位（已扣掉我自己）的折扣 % 或该档位上了多少个号（每个模型分别按自己的对手簿算）
                </span>
                {scope !== "global" && (
                  <label className="ml-auto flex cursor-pointer items-center gap-1 text-[11px]">
                    <input
                      type="checkbox"
                      checked={ownRules}
                      onChange={(e) => {
                        const on = e.target.checked
                        setOwnRules(on)
                        if (on) {
                          setDrafts((entry?.rules ?? entry?.effectiveRules ?? []).map(draftOf))
                        }
                      }}
                      aria-label="单独设置条件规则"
                    />
                    单独设置（不继承上级）
                  </label>
                )}
              </div>

              {scope !== "global" && !ownRules ? (
                <div className="mt-2 space-y-1 text-[11px]">
                  <div className="text-muted-foreground">
                    继承{SOURCE_TEXT[entry?.rulesSource ?? "global"]}规则（{entry?.effectiveRules.length ?? 0} 条，只读）；勾选上面的开关可单独设置。
                  </div>
                  {(entry?.effectiveRules ?? []).length === 0 && (
                    <div className="text-[11px] text-muted-foreground">上级也没有条件规则：全部用默认组合。</div>
                  )}
                  <ol className="space-y-1" >
                    {(entry?.effectiveRules ?? []).map((r, i) => (
                      <li key={r.id || i} className="rounded-sm bg-muted/40 px-2 py-1 text-[11px]">
                        第 {i + 1} 条：{describeCondition(r.when)} → {thenLabel(r)}
                      </li>
                    ))}
                  </ol>
                </div>
              ) : (
                <div className="mt-2 space-y-2">
                  {drafts.map((d, i) => {
                    const err = parsed[i]?.error ?? ""
                    const isCount = d.metric === "count"
                    const preview: StrategyRule = {
                      when: isCount
                        ? (d.op === "between"
                            ? { market: d.market, metric: "count", op: d.op,
                                min: Number(d.min), max: Number(d.max) }
                            : { market: d.market, metric: "count", op: d.op,
                                value: Number(d.value) })
                        : (d.op === "between"
                            ? { market: d.market, op: d.op,
                                min: Number(d.min), max: Number(d.max) }
                            : { market: d.market, op: d.op, value: Number(d.value) }),
                      then: { target: d.target, action: d.action, unit: d.unit },
                    }
                    const num = "h-6 w-20 rounded-sm border border-input bg-background px-1 text-right text-[11px] tabular-nums"
                    return (
                      <div key={d.id} className="rounded-sm border border-border p-2">
                        <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                          <span className="font-medium">第 {i + 1} 条</span>
                          <span className="text-muted-foreground">当</span>
                          <select
                            aria-label={`第 ${i + 1} 条的对手档位`}
                            className="h-6 rounded-sm border border-input bg-background px-1 text-[11px]"
                            value={d.market}
                            onChange={(e) => {
                              const market = e.target.value as RuleMarket
                              const followTarget = d.target === d.market
                              const patch: Partial<RuleDraft> = followTarget
                                ? { market, target: market }
                                : { market }
                              if (d.metric === "count") {
                                patchDraft(d.id, { ...patch, value: "10", min: "1", max: "10" })
                              } else {
                                patchDraft(d.id, { ...patch, value: "89.9", min: "85", max: "90" })
                              }
                            }}
                          >
                            {MARKET_OPTIONS.map((o) => (
                              <option key={o.value} value={o.value}>{o.label}</option>
                            ))}
                          </select>
                          <span className="text-muted-foreground">的</span>
                          <select
                            aria-label={`第 ${i + 1} 条的判断维度`}
                            className="h-6 rounded-sm border border-input bg-background px-1 text-[11px]"
                            value={d.metric}
                            onChange={(e) => {
                              const metric = e.target.value as RuleMetric
                              if (metric === "count") {
                                patchDraft(d.id, { metric, value: "10", min: "1", max: "10" })
                              } else {
                                patchDraft(d.id, { metric, value: "89.9", min: "85", max: "90" })
                              }
                            }}
                          >
                            {METRIC_OPTIONS.map((o) => (
                              <option key={o.value} value={o.value}>{o.label}</option>
                            ))}
                          </select>
                          <select
                            aria-label={`第 ${i + 1} 条的比较方式`}
                            className="h-6 rounded-sm border border-input bg-background px-1 text-[11px]"
                            value={d.op}
                            onChange={(e) => patchDraft(d.id, { op: e.target.value as RuleOp })}
                          >
                            {OP_OPTIONS.map((o) => (
                              <option key={o.value} value={o.value}>{o.label}</option>
                            ))}
                          </select>
                          {d.op === "between" ? (
                            <>
                              <input
                                type="number"
                                step={isCount ? 1 : 0.1}
                                min={isCount ? 0 : 50}
                                max={isCount ? 10000000 : 99.9}
                                aria-label={`第 ${i + 1} 条区间下限（${isCount ? "个数" : "折扣 %"}）`}
                                className={num}
                                value={d.min}
                                onChange={(e) => patchDraft(d.id, { min: e.target.value })}
                              />
                              <span className="text-muted-foreground">~</span>
                              <input
                                type="number"
                                step={isCount ? 1 : 0.1}
                                min={isCount ? 0 : 50}
                                max={isCount ? 10000000 : 99.9}
                                aria-label={`第 ${i + 1} 条区间上限（${isCount ? "个数" : "折扣 %"}）`}
                                className={num}
                                value={d.max}
                                onChange={(e) => patchDraft(d.id, { max: e.target.value })}
                              />
                            </>
                          ) : (
                            <input
                              type="number"
                              step={isCount ? 1 : 0.1}
                              min={isCount ? 0 : 50}
                              max={isCount ? 10000000 : 99.9}
                              aria-label={`第 ${i + 1} 条比较值（${isCount ? "个数" : "折扣 %"}）`}
                              className={num}
                              value={d.value}
                              onChange={(e) => patchDraft(d.id, { value: e.target.value })}
                            />
                          )}
                          <span className="text-muted-foreground">{isCount ? "个" : "%"}</span>
                          <span className="ml-auto flex items-center gap-0.5">
                            <Button
                              size="sm"
                              variant="ghost"
                              className="h-6 px-1.5 text-[11px]"
                              disabled={i === 0}
                              onClick={() => move(i, -1)}
                              aria-label={`第 ${i + 1} 条上移`}
                              title="上移：更靠前的规则优先命中"
                            >
                              ↑
                            </Button>
                            <Button
                              size="sm"
                              variant="ghost"
                              className="h-6 px-1.5 text-[11px]"
                              disabled={i === drafts.length - 1}
                              onClick={() => move(i, 1)}
                              aria-label={`第 ${i + 1} 条下移`}
                              title="下移：优先级降低"
                            >
                              ↓
                            </Button>
                            <Button
                              size="sm"
                              variant="ghost"
                              className="h-6 px-1.5 text-[11px] text-destructive"
                              onClick={() => removeRule(d.id)}
                              aria-label={`删除第 ${i + 1} 条`}
                            >
                              <Trash2 className="h-3 w-3" />
                            </Button>
                          </span>
                        </div>
                        <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px]">
                          <span className="text-muted-foreground">→ 采用</span>
                          <ComboSelects
                            combo={{
                              strategy_target: d.target,
                              strategy_action: d.action,
                              strategy_unit: d.unit,
                            }}
                            onChange={(c) => patchDraft(d.id, {
                              target: c.strategy_target,
                              action: c.strategy_action,
                              unit: c.strategy_unit,
                            })}
                          />
                          <span className="text-muted-foreground">= {thenLabel(preview)}</span>
                        </div>
                        {err && (
                          <p role="alert" className="mt-1 flex items-center gap-1 text-[11px] text-destructive">
                            <TriangleAlert className="h-3 w-3 shrink-0" />
                            {err}
                          </p>
                        )}
                      </div>
                    )
                  })}
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      size="sm"
                      variant="outline"
                      className="h-6 px-2 text-[11px]"
                      onClick={addRule}
                    >
                      <Plus className="h-3 w-3" />
                      添加条件规则
                    </Button>
                    <span className="text-[10px] text-muted-foreground">
                      从上到下判断，第一条命中生效；都没命中用默认组合（{comboLabel(targetCombo)}）
                    </span>
                  </div>
                  {conflicts.length > 0 && (
                    <div className="space-y-0.5 rounded-sm border border-warning/40 bg-warning/10 p-2 text-[11px] text-warning">
                      {conflicts.map((c, i) => (
                        <p key={`${c.a}-${c.b}-${i}`} className="flex items-center gap-1">
                          <TriangleAlert className="h-3 w-3 shrink-0" />
                          {c.text}
                        </p>
                      ))}
                    </div>
                  )}
                  {currentEffective.length > 0 && conflicts.length === 0 && (
                    <div className="text-[10px] text-muted-foreground">
                      生效规则里有 {currentEffective.length} 处重叠提示（按顺序靠前的优先）。
                    </div>
                  )}
                </div>
              )}
            </section>

            <section className="rounded-md border border-border bg-muted/30 p-2.5 text-[11px] text-muted-foreground">
              <div>
                生效顺序：{scope === "global"
                  ? "全局规则 → 全局默认组合"
                  : scope === "upstream"
                    ? `平台 ${slug} 规则 → 平台默认组合 →（未单独设的项继承）全局`
                    : `模型 ${model} 规则 → 模型默认组合 →（未单独设的项继承）平台 → 全局`}
              </div>
              <div className="mt-1">
                当前规则来源：{scope === "global" ? "全局" : rulesSourceLabel}；
                当前默认组合：{scope === "global" ? comboLabel(settings.global.combo) : comboLabel(targetCombo)}
              </div>
              <div className="mt-1">
                同一条件的多条规则重叠时不会同时生效：<b>列表里靠前的第一条优先</b>，可用 ↑/↓ 调整。
                折扣范围 / 手动价仍然优先于条件策略。
              </div>
            </section>
          </div>
        )}

        <DialogFooter>
          <Button variant="ghost" size="sm" onClick={() => onOpenChange(false)} disabled={saving}>
            关闭
          </Button>
          <Button
            size="sm"
            onClick={() => void save()}
            disabled={saving || loading || !settings || !!invalid || (scope !== "global" && (scope === "upstream" ? !slug : !model))}
          >
            {saving ? <Loader2 className="h-3 w-3 animate-spin" /> : null}
            保存
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
