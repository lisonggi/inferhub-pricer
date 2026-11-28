/**
 * 分析面板：回答「没成交是市场没需求，还是我贵了」。
 *
 * 数据只有两条腿（都是平台给的原话，不推测）：
 *   · 我的销量 / 收入 / 实际单价 —— /publisher/analytics，精确到每个模型 × 24h/7d/30d/全期
 *   · 市场价 / 主力价 / 对手家数 —— 撮合簿实时快照（**没有别人的成交量**，平台不提供）
 *
 * 所以这里不画「市场销量」这种不存在的线：只把「我比主力贵多少」和「我卖了多少」
 * 摆在同一张图上，贵不贵、卖不卖得动，一眼就能对出来。
 *
 * 表里混着两个时间基准，表头因此分两组：左边是选中的那个窗口，右边是**现在**的撮合簿。
 */
import { useCallback, useEffect, useMemo, useState } from "react"
import { Loader2, RefreshCw, Search } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { DailyEarnings, GapBar, GapVolume } from "@/components/charts"
import { api } from "@/lib/api"
import { useNow } from "@/lib/use-now"
import { cn, fmtFixed, fmtPct, fmtPrice, fmtTokens, timeAgo } from "@/lib/utils"
import type {
  Analysis as AnalysisData,
  AnalysisModelRow,
  AnalysisVerdict,
  AnalysisWindow,
} from "@/types"

const WINDOWS: { key: AnalysisWindow; label: string }[] = [
  { key: "24h", label: "24 小时" },
  { key: "7d", label: "7 天" },
  { key: "30d", label: "30 天" },
  { key: "all", label: "全期" },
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
    why: "你比主力贵。想接单就得把折扣调到主力价那一档。",
  },
  borderline: {
    label: "几乎持平",
    tone: "outline",
    why: "和主力价几乎持平（差不到 0.5pp），价格解释不了零成交 —— 更像需求问题。",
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

export function Analysis() {
  const [win, setWin] = useState<AnalysisWindow>("24h")
  const [data, setData] = useState<AnalysisData | null>(null)
  const [loading, setLoading] = useState(false)
  const [err, setErr] = useState("")
  const [q, setQ] = useState("")
  const [filter, setFilter] = useState<AnalysisVerdict | null>(null)
  const [sort, setSort] = useState<{ key: SortKey; desc: boolean }>({ key: "earnings", desc: true })
  const [picked, setPicked] = useState<string | null>(null)
  const now = useNow(1000)

  const load = useCallback(
    async (force = false) => {
      setLoading(true)
      try {
        const out = await api.analysis(win, force)
        setData(out)
        setErr("")
      } catch (e) {
        setErr((e as Error).message)
      } finally {
        setLoading(false)
      }
    },
    [win]
  )

  useEffect(() => {
    void load()
    const t = setInterval(() => void load(), 60_000)
    return () => clearInterval(t)
  }, [load])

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

  const selected = useMemo(() => {
    // 选中的模型不在这个窗口里（切了窗口 / 筛选掉了）就落到第一名；
    // 优先选一个「有挂单价」的行 —— 否则右侧明细全是破折号
    return (
      all.find((r) => r.model === picked) ??
      all.find((r) => r.inPool) ??
      all[0] ??
      null
    )
  }, [all, picked])
  const active = selected?.model ?? null
  const unpriced = all.filter((r) => r.gapPp === null).length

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
      {/* 控制条 */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-b border-border bg-card px-3 py-1.5 text-[11px]">
        <div className="flex items-center rounded-sm border border-border p-0.5" role="group" aria-label="时间窗口">
          {WINDOWS.map((w) => (
            <button
              key={w.key}
              type="button"
              aria-pressed={win === w.key}
              onClick={() => setWin(w.key)}
              className={cn(
                "px-2 py-0.5 text-[11px] transition-colors",
                win === w.key ? "bg-accent text-accent-foreground" : "text-muted-foreground hover:text-foreground"
              )}
            >
              {w.label}
            </button>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-1" role="group" aria-label="按结论筛选">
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
        </div>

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

        <span className="num text-muted-foreground">
          {data
            ? `${timeAgo((now - data.ts * 1000) / 1000)} · 数据读于 ${new Date(data.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false })}`
            : "读取中…"}
        </span>
        <Button
          size="sm"
          variant="outline"
          className="h-6 px-2 text-[11px]"
          onClick={() => void load(true)}
          disabled={loading}
          title="重新向平台要一份分析数据（只读，不改价；平台自己缓存约 2 分钟）"
        >
          {loading ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
          刷新数据
        </Button>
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
          sub="$/Mtok = 收入 ÷ 卖出 token"
        />
        <Kpi label="卖出 token" value={fmtTokens(totals?.tokens ?? 0)} sub="输入 + 输出" />
        <Kpi
          label="模型"
          value={String(all.length)}
          sub={`需求差 ${counts.no_demand ?? 0} · 价贵了 ${counts.too_expensive ?? 0} · 无在售 ${counts.not_listed ?? 0}`}
        />
      </div>

      {/* 两张图 */}
      <div className="grid shrink-0 border-b border-border lg:grid-cols-2">
        <div className="border-b border-border px-3 pb-1.5 pt-2 lg:border-b-0 lg:border-r">
          <div className="flex items-baseline justify-between">
            <h2 className="text-[11px] font-medium">最近 30 天 · 每日收入</h2>
            <span className="text-[10px] text-muted-foreground">不随窗口变化 · 线 = 7 日均线</span>
          </div>
          <DailyEarnings data={data?.daily ?? []} />
        </div>
        <div className="px-3 pb-1.5 pt-2">
          <div className="flex items-baseline justify-between">
            <h2 className="text-[11px] font-medium">每个模型：价差 × 成交</h2>
            <span className="text-[10px] text-muted-foreground">气泡 = 收入 · 点一下看明细</span>
          </div>
          <GapVolume rows={all} selected={active} onPick={setPicked} />
          {unpriced > 0 && (
            <div className="num text-[10px] text-muted-foreground">{unpriced} 个模型没有挂单价，未上图</div>
          )}
        </div>
      </div>

      {/* 表 + 明细 */}
      <div className="flex min-h-0 flex-1">
        <div className="flex min-h-[180px] min-w-0 flex-1 flex-col">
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
                  <th scope="col" className="px-2 py-1.5 text-right font-normal text-muted-foreground">主力价</th>
                  {head("gap", "价差", "text-right", "我的折扣 − 主力价：正 = 我比主力便宜")}
                  {head("sellers", "对手", "text-right", "撮合簿里除我以外仍挂着的家数")}
                  <th scope="col" className="px-2 py-1.5 text-right font-normal text-muted-foreground" title="这个上游当前在售的账号数（平台口径 routable）">在售</th>
                  <th scope="col" className="px-2 py-1.5 text-left font-normal text-muted-foreground">结论</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr
                    key={r.model}
                    onClick={() => setPicked(r.model)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault()
                        setPicked(r.model)
                      }
                    }}
                    tabIndex={0}
                    aria-selected={active === r.model}
                    className={cn(
                      "row-skip cursor-pointer border-b border-border/70 hover:bg-accent/50",
                      active === r.model && "desk-row-selected"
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
                      <Badge variant={VERDICT[r.verdict].tone} title={VERDICT[r.verdict].why}>
                        {VERDICT[r.verdict].label}
                      </Badge>
                    </td>
                  </tr>
                ))}
                {rows.length === 0 && (
                  <tr>
                    <td colSpan={10} className="px-3 py-10 text-center text-[12px] text-muted-foreground">
                      {loading && !data ? "正在读分析数据…" : q || filter ? "没有匹配的模型" : "这个窗口里没有模型数据"}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
          <div className="border-t border-border px-3 py-1 text-[10px] text-muted-foreground">
            平台只给自己的流水，<b className="text-foreground">不提供别人的成交量</b>；
            「需求差」= 不比主力贵却零成交，「价贵了」= 比主力贵 0.5pp 以上。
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
        <Fact k="主力价" v={quote(row.refPct)} />
        <Fact k="市场最低价" v={quote(row.floorPct)} />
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
