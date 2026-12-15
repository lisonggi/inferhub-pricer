/**
 * 分析面板：回答「没成交是市场没需求，还是我卖贵了」。
 *
 * 三份数据，各管一件事：
 *   · 窗口合计 / 逐模型销量金额单价 —— 平台 /publisher/analytics（精确，服务端已聚合）
 *   · 时间线（成交笔数 / 我的价 / 市场最便宜档 / 对手家数）—— 决策日志（`timeline.py`）
 *   · 当前撮合簿（我的折扣 / 主力档 / 价差 / 在售）—— 上一拍的行契约
 *
 * 平台**不给别人的成交量**，所以没有「市场销量」这条线；能比的只有价格与对手家数。
 * 时间线是稀疏采样（日志只在结论变化时写一行），所以线断在哪里就是哪里。
 */
import { useCallback, useEffect, useMemo, useState } from "react"
import { Loader2, RefreshCw, Search } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { GapBar, PriceChart, VolumeChart } from "@/components/charts"
import { api } from "@/lib/api"
import { useNow } from "@/lib/use-now"
import { cn, fmtFixed, fmtPct, fmtPrice, fmtTokens } from "@/lib/utils"
import type {
  Analysis as AnalysisData,
  AnalysisModelRow,
  AnalysisTimeline,
  AnalysisVerdict,
  AnalysisWindow,
  TimelinePoint,
} from "@/types"

const WINDOWS: { key: AnalysisWindow; label: string }[] = [
  { key: "24h", label: "24 小时" },
  { key: "7d", label: "7 天" },
  { key: "30d", label: "30 天" },
  { key: "all", label: "全期" },
]

const RANGES: { hours: number; label: string }[] = [
  { hours: 1, label: "1h" },
  { hours: 3, label: "3h" },
  { hours: 6, label: "6h" },
  { hours: 12, label: "12h" },
  { hours: 24, label: "24h" },
]

/** 结论的展示口径：标签 / 徽章颜色 / 一句话（唯一一份）。 */
const VERDICT: Record<
  AnalysisVerdict,
  { label: string; tone: "success" | "secondary" | "warning" | "destructive" | "outline"; why: string }
> = {
  selling: { label: "有成交", tone: "secondary", why: "这个窗口里有成交，价格不是问题。" },
  no_demand: {
    label: "需求差",
    tone: "secondary",
    why: "你不比主力贵，仍然没有成交 —— 这段时间这个模型就没多少人买。",
  },
  too_expensive: {
    label: "价贵了",
    tone: "warning",
    why: "你比主力贵。想接单就得把折扣调到主力档那一档。",
  },
  borderline: {
    label: "几乎持平",
    tone: "outline",
    why: "和主力档几乎持平（差不到 0.5pp），价格解释不了零成交 —— 更像需求问题。",
  },
  not_listed: {
    label: "无在售",
    tone: "destructive",
    why: "这个上游没有在售账号（或额度耗尽），平台不会把单派给你。",
  },
  paused: { label: "停售中", tone: "outline", why: "你自己停售了这个模型，平台不会派单。" },
  unknown: { label: "无数据", tone: "outline", why: "撮合簿里没有这个模型的挂单价，判断不了。" },
}

const ORDER: AnalysisVerdict[] = [
  "selling",
  "no_demand",
  "borderline",
  "too_expensive",
  "not_listed",
  "paused",
  "unknown",
]

/** 每行的具体证据：结论列放这个（通用的解释只留在右侧明细，别在表里复读同一句）。 */
function evidence(r: AnalysisModelRow): string {
  const gap = r.gapPp
  const gapText =
    gap == null
      ? null
      : Math.abs(gap) < 0.05
        ? "与主力持平"
        : gap > 0
          ? `比主力便宜 ${gap.toFixed(1)}pp`
          : `比主力贵 ${Math.abs(gap).toFixed(1)}pp`
  switch (r.verdict) {
    case "selling":
      return `${(r.reqs ?? 0).toLocaleString("zh-CN")} 笔${gapText ? ` · ${gapText}` : ""}`
    case "no_demand":
      return `0 笔 · ${gapText ?? "价格不比主力高"}`
    case "too_expensive":
      return `0 笔 · ${gapText ?? "比主力贵"}`
    case "borderline":
      return `0 笔 · ${gapText ?? "与主力几乎持平"}`
    case "not_listed":
      return `在售 ${r.onsale ?? 0} 个账号，平台不派单`
    case "paused":
      return "你停售了这个模型"
    default:
      return "撮合簿里没有挂单价"
  }
}

type SortKey = "model" | "reqs" | "earnings" | "unitPrice" | "gap" | "sellers"

const numeric = (r: AnalysisModelRow, key: SortKey): number => {
  switch (key) {
    case "reqs":
      return r.reqs ?? -1
    case "unitPrice":
      return r.unitPrice ?? -1
    case "gap":
      return r.gapPp ?? -1e9
    case "sellers":
      return r.sellers ?? -1
    default:
      return r.earnings
  }
}

function clock(ts: number | null | undefined): string {
  if (!ts) return "—"
  return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" })
}

export function Analysis({ upstream = "" }: { upstream?: string }) {
  const [win, setWin] = useState<AnalysisWindow>("24h")
  const [hours, setHours] = useState(6)
  const [model, setModel] = useState<string | null>(null)
  const [data, setData] = useState<AnalysisData | null>(null)
  const [line, setLine] = useState<AnalysisTimeline | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState("")
  const [q, setQ] = useState("")
  const [filter, setFilter] = useState<AnalysisVerdict | null>(null)
  const [sort, setSort] = useState<{ key: SortKey; desc: boolean }>({ key: "earnings", desc: true })
  const [picked, setPicked] = useState<string | null>(null)
  const now = useNow(1000)

  const loadAnalytics = useCallback(
    async (force = false) => {
      setBusy(true)
      try {
        setData(await api.analysis(win, force, upstream))
        setErr("")
      } catch (e) {
        setErr((e as Error).message)
      } finally {
        setBusy(false)
      }
    },
    [win, upstream]
  )

  // 换平台：模型选择和时间线都回到"这个平台里最活跃的那个"
  useEffect(() => {
    setModel(null)
    setPicked(null)
  }, [upstream])

  // 时间线的模型默认跟着「最活跃的那个」走（全部模型看不到价格）
  const active = model ?? line?.models[0]?.model ?? ""

  const loadTimeline = useCallback(async () => {
    try {
      setLine(await api.timeline(active, hours, upstream))
    } catch (e) {
      setErr((e as Error).message)
    }
  }, [active, hours, upstream])

  useEffect(() => {
    void loadAnalytics()
    const t = setInterval(() => void loadAnalytics(), 60_000)
    return () => clearInterval(t)
  }, [loadAnalytics])

  useEffect(() => {
    void loadTimeline()
    const t = setInterval(() => void loadTimeline(), 30_000)
    return () => clearInterval(t)
  }, [loadTimeline])

  const totals = data?.totals
  const all = useMemo(() => data?.models ?? [], [data])

  const counts = useMemo(() => {
    const out: Partial<Record<AnalysisVerdict, number>> = {}
    for (const r of all) out[r.verdict] = (out[r.verdict] ?? 0) + 1
    return out
  }, [all])

  const rows = useMemo(() => {
    let list = all
    if (filter) list = list.filter((r) => r.verdict === filter)
    const s = q.trim().toLowerCase()
    if (s) {
      list = list.filter(
        (r) =>
          r.model.toLowerCase().includes(s) ||
          r.label.toLowerCase().includes(s) ||
          r.upstream.toLowerCase().includes(s)
      )
    }
    const dir = sort.desc ? -1 : 1
    return [...list].sort((a, b) => {
      if (sort.key === "model") return a.model.localeCompare(b.model) * dir
      return (numeric(a, sort.key) - numeric(b, sort.key)) * dir
    })
  }, [all, filter, q, sort])

  const selected = useMemo(
    () => all.find((r) => r.model === picked) ?? all.find((r) => r.inPool) ?? all[0] ?? null,
    [all, picked]
  )

  const points: TimelinePoint[] = line?.rows ?? []
  const last = points[points.length - 1]
  const first = points[0]
  const priceRows = active ? points : []
  const coverage = line?.coverage
  const coveredHours = coverage?.from && coverage?.to ? (coverage.to - coverage.from) / 3600 : 0
  const lastAgeMin = last ? Math.max(0, (Date.now() / 1000 - last.t) / 60) : 0
  const spanHours = first && last ? (last.t - first.t) / 3600 : 0

  /** 窗口首尾对比：量在跌、对手在涨？这是「市场差还是我差」唯一能算出来的证据。 */
  const trend = useMemo(() => {
    if (points.length < 3) return null
    const a = points[0]
    const b = points[points.length - 1]
    const delta = (x: number | null | undefined, y: number | null | undefined) =>
      typeof x === "number" && typeof y === "number" && x !== 0 ? ((y - x) / x) * 100 : null
    const n = delta(a.n, b.n)
    const sellers = delta(a.sellers, b.sellers)
    const my = delta(a.my ?? a.floor, b.my ?? b.floor)
    let hint = "量基本持平"
    if (n === null) hint = ""
    else if (sellers !== null && Math.abs(sellers) >= 100) {
      // 一场窗口里对手家数翻倍/腰斩，多半是撮合簿口径或换了一批挂单，先别当成"竞争加剧"
      hint = "对手家数有跳变：先看绝对量，别急着归因"
    } else if (n <= -15) {
      if (sellers !== null && sellers >= 5) hint = "量跌、对手在变多：更像竞争"
      else if (my !== null && my <= -3) hint = "量跌、价也降过（市场在降价）：降价没换来量"
      else if (my !== null && my >= 3) hint = "量跌、价还抬过：价贵了"
      else if (sellers !== null && sellers <= -5) hint = "量跌、对手在撤：市场在缩"
      else hint = "量跌、价与对手都基本没动：更像需求"
    } else if (n >= 15) hint = "量在涨"
    return { n, sellers, my, hint }
  }, [points])

  const deltaText = (v: number | null) =>
    v === null ? "—" : `${v > 0 ? "+" : ""}${v.toFixed(0)}%`

  const options = useMemo(() => {
    const list = (line?.models ?? []).map((m) => m.model)
    if (active && !list.includes(active)) list.unshift(active)
    if (selected && !list.includes(selected.model)) list.push(selected.model)
    return list
  }, [line, active, selected])

  const head = (key: SortKey, label: string, align = "text-right", hint?: string) => (
    <th
      scope="col"
      aria-sort={sort.key === key ? (sort.desc ? "descending" : "ascending") : "none"}
      title={hint}
      className={cn("whitespace-nowrap px-2 py-1.5 font-normal", align)}
    >
      <button
        type="button"
        onClick={() => setSort((s) => ({ key, desc: s.key === key ? !s.desc : key !== "model" }))}
        className={cn("hover:text-foreground", sort.key === key ? "text-foreground" : "text-muted-foreground")}
      >
        {label}
        {sort.key === key ? (sort.desc ? " ↓" : " ↑") : ""}
      </button>
    </th>
  )

  return (
    <section className="flex min-h-0 flex-1 flex-col">
      {/* 控制条：统计窗口 / 图表跨度 / 模型 */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-b border-border bg-card px-3 py-1.5 text-[11px]">
        {upstream && (
          <span className="rounded-sm border border-primary/50 bg-primary/10 px-1.5 py-0.5 text-[10px] text-primary"
                title="只统计这一个平台的数据；换平台在顶部状态条切">
            {upstream}
          </span>
        )}
        <div className="flex items-center gap-1">
          <span className="text-[10px] text-muted-foreground">统计窗口</span>
          <div className="flex items-center rounded-sm border border-border p-0.5" role="group" aria-label="统计窗口">
            {WINDOWS.map((w) => (
              <button
                key={w.key}
                type="button"
                aria-pressed={win === w.key}
                onClick={() => setWin(w.key)}
                className={cn(
                  "px-1.5 py-0.5 text-[11px] transition-colors",
                  win === w.key ? "bg-accent text-accent-foreground" : "text-muted-foreground hover:text-foreground"
                )}
              >
                {w.label}
              </button>
            ))}
          </div>
        </div>

        <div className="flex items-center gap-1">
          <span className="text-[10px] text-muted-foreground">图表跨度</span>
          <div className="flex items-center rounded-sm border border-border p-0.5" role="group" aria-label="图表跨度">
            {RANGES.map((r) => (
              <button
                key={r.hours}
                type="button"
                aria-pressed={hours === r.hours}
                onClick={() => setHours(r.hours)}
                className={cn(
                  "num px-1.5 py-0.5 text-[11px] transition-colors",
                  hours === r.hours ? "bg-accent text-accent-foreground" : "text-muted-foreground hover:text-foreground"
                )}
              >
                {r.label}
              </button>
            ))}
          </div>
        </div>

        <select
          value={active}
          onChange={(e) => {
            setModel(e.target.value)
            if (e.target.value) setPicked(e.target.value)
          }}
          aria-label="选择模型"
          className="h-6 max-w-[260px] rounded-sm border border-input bg-background px-1.5 text-[11px] focus-visible:border-primary"
        >
          <option value="">全部模型（合计成交 / 对手）</option>
          {options.map((m) => (
            <option key={m} value={m}>{m}</option>
          ))}
        </select>

        <span className="num text-muted-foreground">
          {points.length > 0
            ? `本图 ${clock(points[0].t)}–${clock(last?.t)} · ${points.length} 点${
                lastAgeMin >= 20
                  ? `（末次采样 ${lastAgeMin >= 120 ? `${Math.round(lastAgeMin / 60)} 小时` : `${Math.round(lastAgeMin)} 分钟`}前）`
                  : ""
              }${coveredHours < hours * 0.8 ? "（日志历史还不够长）" : ""}`
            : coverage?.from
              ? `日志覆盖 ${clock(coverage.from)}→${clock(coverage.to)}，本模型无点`
              : "日志里还没有数据"}
        </span>

        <div className="ml-auto flex items-center gap-2">
          <span className="num text-muted-foreground">
            {data ? `合计读于 ${clock(data.ts)}` : "读取中…"}
          </span>
          <Button
            size="sm"
            variant="outline"
            className="h-6 px-2 text-[11px]"
            onClick={() => {
              void loadAnalytics(true)
              void loadTimeline()
            }}
            disabled={busy}
            title="重新读平台合计（只读，不改价）与决策日志"
          >
            {busy ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
            刷新
          </Button>
        </div>
      </div>

      {(err || data?.error) && (
        <div className="border-b border-border bg-warning/[0.08] px-3 py-1 text-[11px] text-warning">
          {err || data?.error}
        </div>
      )}

      {/* 窗口合计 */}
      <div className="grid shrink-0 grid-cols-2 border-b border-border sm:grid-cols-3 xl:grid-cols-5">
        <Kpi label="成交" value={`${(totals?.reqs ?? 0).toLocaleString("zh-CN")} 笔`} sub={`有成交的模型 ${counts.selling ?? 0}`} />
        <Kpi label="收入" value={`$${fmtFixed(totals?.earnings ?? 0, 2)}`} sub="平台结算口径" />
        <Kpi
          label="实际单价"
          value={totals?.unitPrice == null ? "—" : `$${fmtPrice(totals.unitPrice, 4)}`}
          sub="$/Mtok：收入 × 10⁶ ÷ 卖出 token"
        />
        <Kpi label="卖出 token" value={fmtTokens(totals?.tokens ?? 0)} sub="输入 + 输出" />
        <Kpi
          label="模型"
          value={String(all.length)}
          sub={`需求差 ${counts.no_demand ?? 0} · 价贵了 ${counts.too_expensive ?? 0} · 无在售 ${counts.not_listed ?? 0}`}
        />
      </div>

      {/* 时间线：成交 + 对手 / 我的价 vs 市场最便宜档 */}
      <div className="grid shrink-0 border-b border-border lg:grid-cols-2">
        <div className="border-b border-border px-3 pb-1.5 pt-2 lg:border-b-0 lg:border-r">
          <div className="flex flex-wrap items-baseline justify-between gap-x-2">
            <h2 className="text-[11px] font-medium">
              成交量 · 30 分钟滚动
              <span className="ml-2 text-[10px] font-normal text-muted-foreground">平台不提供市场总量，只能看我的</span>
            </h2>
            <span className="num flex items-center gap-2 text-[10px] text-muted-foreground">
              {last ? (
                <>
                  <span className="inline-flex items-center gap-1" title="我最近 30 分钟的成交笔数（滚动窗口，不是整段合计）">
                    <span className="h-[2px] w-3.5 bg-primary" />
                    30 分钟 {last.n} 笔
                  </span>
                  <span className="inline-flex items-center gap-1" title="右轴只展开对手家数的实际范围，刻度值就是绝对家数">
                    <span className="w-3.5 border-t border-dashed border-muted-foreground" />
                    对手 {last.sellers ?? "—"} 家（右轴）
                  </span>
                </>
              ) : (
                "—"
              )}
            </span>
          </div>
          <VolumeChart rows={points} />
        </div>
        <div className="px-3 pb-1.5 pt-2">
          <div className="flex flex-wrap items-baseline justify-between gap-x-2">
            <h2 className="text-[11px] font-medium">我的挂单价 vs 市场最便宜档（$/Mtok）</h2>
            <span className="num flex items-center gap-2 text-[10px] text-muted-foreground">
              {active && last ? (
                <>
                  <span className="inline-flex items-center gap-1">
                    <span className="h-[2px] w-3.5 bg-primary" />
                    我 {fmtPrice(last.my ?? null, 6)}
                  </span>
                  <span className="inline-flex items-center gap-1">
                    <span className="w-3.5 border-t border-dashed border-muted-foreground" />
                    最低 {fmtPrice(last.floor ?? null, 6)}
                  </span>
                  <span>
                    {last.gapPp == null
                      ? ""
                      : Math.abs(last.gapPp) < 0.05
                        ? "重合（我在最便宜档）"
                        : `${last.gapPp > 0 ? "便宜" : "贵"} ${Math.abs(last.gapPp).toFixed(1)}pp`}
                  </span>
                </>
              ) : (
                "选一个模型看价格"
              )}
            </span>
          </div>
          <PriceChart rows={priceRows} />
        </div>
      </div>

      {/* 窗口首尾对比：一句话回答「量为什么掉了」 */}
      {trend && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 border-b border-border bg-card/40 px-3 py-1 text-[10px] text-muted-foreground">
          <span>首尾对比（{spanHours.toFixed(1)}h）</span>
          <span className="num">
            成交 {first?.n ?? "—"} → {last?.n ?? "—"}（{deltaText(trend.n)}）
          </span>
          <span className="num">
            对手 {first?.sellers ?? "—"} → {last?.sellers ?? "—"}（{deltaText(trend.sellers)}）
          </span>
          {last?.my != null && (
            <span className="num">
              我的价 {fmtPrice(first?.my ?? null, 6)} → {fmtPrice(last.my, 6)}（{deltaText(trend.my)}）
            </span>
          )}
          {trend.hint && <span className="brass">{trend.hint}</span>}
        </div>
      )}

      {/* 表 */}
      <div className="flex min-h-0 flex-1">
        <div className="flex min-h-[170px] min-w-0 flex-1 flex-col">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 border-b border-border px-3 py-1 text-[11px]">
            {[{ key: null as AnalysisVerdict | null, label: "全部", n: all.length }, ...ORDER.map((key) => ({
              key,
              label: VERDICT[key].label,
              n: counts[key] ?? 0,
            }))].filter((c) => c.key === null || c.n > 0).map((c) => (
              <button
                key={c.label}
                type="button"
                aria-pressed={filter === c.key}
                onClick={() => setFilter((cur) => (cur === c.key ? null : c.key))}
                className={cn(
                  "num rounded-sm border px-1.5 py-0.5 text-[10px] transition-colors",
                  filter === c.key
                    ? "border-primary/60 bg-primary/[0.12] text-foreground"
                    : "border-border text-muted-foreground hover:text-foreground"
                )}
              >
                {c.label} {c.n}
              </button>
            ))}
            <div className="relative ml-auto">
              <Search className="pointer-events-none absolute left-1.5 top-1/2 h-3 w-3 -translate-y-1/2 text-muted-foreground" />
              <input
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder="搜索模型 / 上游…"
                type="search"
                name="analysis-filter"
                autoComplete="off"
                spellCheck={false}
                aria-label="搜索模型或上游"
                className="h-6 w-40 rounded-sm border border-input bg-background pl-6 pr-1.5 text-[11px] focus-visible:border-primary"
              />
            </div>
          </div>
          <div className="min-h-0 flex-1 overflow-auto">
            <table
              className="w-full min-w-[1000px] table-fixed border-separate border-spacing-0 text-[12px]"
              aria-label="每个模型的销量与位置"
            >
              <colgroup>
                <col className="w-[240px]" />
                <col className="w-[58px]" />
                <col className="w-[82px]" />
                <col className="w-[90px]" />
                <col className="w-[68px]" />
                <col className="w-[68px]" />
                <col className="w-[112px]" />
                <col className="w-[60px]" />
                <col className="w-[58px]" />
                <col />
              </colgroup>
              <thead className="sticky top-0 z-20">
                <tr className="desk-head text-[10px]">
                  <th scope="col" rowSpan={2} className="px-2 py-1 text-left font-normal text-muted-foreground">
                    模型
                  </th>
                  <th scope="col" colSpan={3} className="border-l border-border px-2 py-1 text-left font-normal text-muted-foreground">
                    窗口内 · 成交 / 收入 / 单价
                  </th>
                  <th scope="col" colSpan={6} className="border-l border-border px-2 py-1 text-left font-normal text-muted-foreground">
                    当前撮合簿
                  </th>
                </tr>
                <tr className="desk-head text-[10px]">
                  {head("reqs", "成交")}
                  {head("earnings", "收入")}
                  {head("unitPrice", "单价", "text-right", "这个窗口的实际卖出价（$/Mtok，含缓存命中）")}
                  <th scope="col" className="border-l border-border px-2 py-1.5 text-right font-normal text-muted-foreground">我的折扣</th>
                  <th scope="col" className="px-2 py-1.5 text-right font-normal text-muted-foreground">主力档</th>
                  {head("gap", "价差", "text-right", "我的折扣 − 主力档：正 = 我比主力便宜")}
                  {head("sellers", "对手", "text-right", "撮合簿里除我以外仍挂着的家数")}
                  <th scope="col" className="px-2 py-1.5 text-right font-normal text-muted-foreground" title="这个上游当前在售的账号数（平台口径 routable）">在售</th>
                  <th scope="col" className="px-2 py-1.5 text-left font-normal text-muted-foreground">结论</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr
                    key={r.model}
                    onClick={() => {
                      setPicked(r.model)
                      setModel(r.model)
                    }}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault()
                        setPicked(r.model)
                        setModel(r.model)
                      }
                    }}
                    tabIndex={0}
                    aria-selected={selected?.model === r.model}
                    className={cn(
                      "row-skip cursor-pointer border-b border-border/70 hover:bg-accent/50",
                      selected?.model === r.model && "desk-row-selected"
                    )}
                  >
                    <td className="max-w-0 truncate px-2 py-[6px] font-medium" translate="no" title={r.model}>
                      {r.model}
                    </td>
                    <td className="num px-2 py-[6px] text-right">{(r.reqs ?? 0).toLocaleString("zh-CN")}</td>
                    <td className={cn("num px-2 py-[6px] text-right", r.earnings > 0 ? "" : "text-muted-foreground")}>
                      ${fmtFixed(r.earnings, 2)}
                    </td>
                    <td className="num px-2 py-[6px] text-right text-muted-foreground">
                      {r.unitPrice === null ? "—" : `$${fmtPrice(r.unitPrice, 4)}`}
                    </td>
                    <td className="num border-l border-border/60 px-2 py-[6px] text-right">
                      {r.myPct === null ? <span className="text-muted-foreground">未挂</span> : fmtPct(r.myPct)}
                    </td>
                    <td className="num px-2 py-[6px] text-right text-muted-foreground">{fmtPct(r.refPct)}</td>
                    <td className="px-2 py-[6px] text-right">
                      <GapBar gap={r.gapPp} />
                    </td>
                    <td className="num px-2 py-[6px] text-right text-muted-foreground">{r.sellers ?? "—"}</td>
                    <td className={cn("num px-2 py-[6px] text-right", (r.onsale ?? 1) === 0 && "text-down")}>
                      {r.onsale ?? "—"}
                    </td>
                    <td className="px-2 py-[6px]">
                      <div className="flex items-center gap-2">
                        <Badge variant={VERDICT[r.verdict].tone}>{VERDICT[r.verdict].label}</Badge>
                        <span className="truncate text-[10px] text-muted-foreground" title={VERDICT[r.verdict].why}>
                          {evidence(r)}
                        </span>
                      </div>
                    </td>
                  </tr>
                ))}
                {rows.length === 0 && (
                  <tr>
                    <td colSpan={10} className="px-3 py-8 text-center text-[12px] text-muted-foreground">
                      {busy && !data ? "正在读分析数据…" : q || filter ? "没有匹配的模型" : "这个窗口里没有模型数据"}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
          {points.length > 0 && (
            <div className="shrink-0 border-t border-border">
              <div className="flex items-center justify-between px-3 pt-1 text-[10px] text-muted-foreground">
                <span>最近采样 —— 结论变化时才写一条，所以不是每分钟</span>
                <span className="num" translate="no">{active || "全部模型合计"}</span>
              </div>
              <div className="px-3 pb-1">
                <table className="w-full border-separate border-spacing-0 text-[10px]">
                  <thead>
                    <tr className="text-muted-foreground">
                      <th className="py-0.5 text-left font-normal">时间</th>
                      <th className="py-0.5 text-right font-normal">成交</th>
                      {active && <th className="py-0.5 text-right font-normal">我的价</th>}
                      {active && <th className="py-0.5 text-right font-normal">最便宜档</th>}
                      <th className="py-0.5 text-right font-normal">对手</th>
                      <th className="py-0.5 text-right font-normal">价差</th>
                    </tr>
                  </thead>
                  <tbody>
                    {points.slice(-3).reverse().map((p) => (
                      <tr key={p.t} className="border-t border-border/50">
                        <td className="num py-[2px] text-left">{clock(p.t)}</td>
                        <td className="num py-[2px] text-right">{p.n}</td>
                        {active && (
                          <td className="num py-[2px] text-right">{fmtPrice(p.my ?? null, 6)}</td>
                        )}
                        {active && (
                          <td className="num py-[2px] text-right text-muted-foreground">
                            {fmtPrice(p.floor ?? null, 6)}
                          </td>
                        )}
                        <td className="num py-[2px] text-right text-muted-foreground">{p.sellers ?? "—"}</td>
                        <td
                          className={cn(
                            "num py-[2px] text-right",
                            p.gapPp != null && p.gapPp < -0.05 && "text-down"
                          )}
                        >
                          {p.gapPp == null ? "—" : `${p.gapPp > 0 ? "+" : ""}${p.gapPp.toFixed(1)}`}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
          <div className="border-t border-border px-3 py-1 text-[10px] text-muted-foreground">
            平台只给自己的流水，<b className="text-foreground">不提供别人的成交量</b>；所以能比的只有价格、对手家数。
          </div>
          <div className="border-t border-border xl:hidden">
            <Detail row={selected} />
          </div>
        </div>

        <aside className="hidden w-[300px] shrink-0 overflow-y-auto border-l border-border xl:block">
          <Detail row={selected} />
        </aside>
      </div>
    </section>
  )
}

function Kpi({ label, value, sub }: { label: string; value: string; sub: string }) {
  return (
    <div className="border-b border-r border-border px-3 py-1 last:border-r-0">
      <div className="text-[10px] text-muted-foreground">{label}</div>
      <div className="num text-[17px] font-semibold leading-tight">{value}</div>
      <div className="truncate text-[10px] text-muted-foreground" title={sub}>{sub}</div>
    </div>
  )
}

function Detail({ row }: { row: AnalysisModelRow | null }) {
  if (!row) {
    return <div className="px-3 py-6 text-[11px] text-muted-foreground">选一个模型看明细。</div>
  }
  const v = VERDICT[row.verdict]
  const gap = row.gapPp
  const quote = (p: number | null) => (p === null ? "—" : fmtPct(p))
  return (
    <div className="flex flex-col gap-1.5 px-3 py-2">
      <div className="min-w-0">
        <div className="truncate text-[13px] font-semibold" translate="no" title={row.model}>{row.model}</div>
        <div className="truncate text-[10px] text-muted-foreground">上游 {row.upstream}</div>
      </div>
      <div className="flex items-center gap-1.5">
        <Badge variant={v.tone}>{v.label}</Badge>
        {row.verdict === "too_expensive" && gap !== null && (
          <span className="num text-[10px] text-muted-foreground">差 {Math.abs(gap).toFixed(1)}pp</span>
        )}
      </div>
      <p className="text-[11px] leading-snug text-muted-foreground">{v.why}</p>

      <dl className="grid grid-cols-2 gap-x-3 gap-y-1 border-t border-border pt-2 text-[11px]">
        <Fact k="成交" v={`${(row.reqs ?? 0).toLocaleString("zh-CN")} 笔`} />
        <Fact k="收入" v={`$${fmtFixed(row.earnings, 2)}`} />
        <Fact k="单价" v={row.unitPrice === null ? "—" : `$${fmtPrice(row.unitPrice, 4)}/Mtok`} />
        <Fact k="卖出 token" v={fmtTokens(row.tokens)} />
        <Fact k="输入" v={fmtTokens(row.tokensIn)} />
        <Fact k="输出" v={fmtTokens(row.tokensOut)} />
      </dl>

      <dl className="grid grid-cols-2 gap-x-3 gap-y-1 border-t border-border pt-2 text-[11px]">
        <Fact k="我的折扣" v={quote(row.myPct)} />
        <Fact k="主力档" v={quote(row.refPct)} />
        <Fact k="市场最便宜档" v={quote(row.floorPct)} />
        <Fact
          k="价差"
          v={gap === null ? "—" : `${gap > 0 ? "+" : ""}${gap.toFixed(1)}pp`}
          tone={gap === null ? undefined : gap < 0 ? "down" : "plain"}
        />
        <Fact k="对手家数" v={row.sellers === null ? "—" : String(row.sellers)} />
        <Fact k="在售账号" v={row.onsale === null ? "—" : String(row.onsale)} />
        <Fact k="平均剩余额度" v={row.quota === null ? "—" : `${row.quota.toFixed(0)}%`} />
        <Fact k="挂单状态" v={row.paused ? "已停售" : row.inPool ? "已挂单" : "未挂单"} />
      </dl>

      <div className="border-t border-border pt-2 text-[10px] text-muted-foreground">
        单价是这个窗口里的实际卖出价（含缓存命中），和挂单价不是一回事。
      </div>
    </div>
  )
}

function Fact({ k, v, tone }: { k: string; v: string; tone?: "down" | "plain" }) {
  return (
    <>
      <dt className="text-muted-foreground">{k}</dt>
      <dd className={cn("num text-right", tone === "down" && "text-down")}>{v}</dd>
    </>
  )
}
