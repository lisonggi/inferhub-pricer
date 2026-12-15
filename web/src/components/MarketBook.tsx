/**
 * 全市场订单簿：公开目录里 200+ 个模型的当前最便宜档、价位密度、价差。
 *
 * 这里不看「我的决策」，只看市场长什么样 —— 用来核对「我的模型」页里的市场主力档。
 * 数据来自 /v1/models + /market（后端 stale-while-revalidate，前端只管排序与筛选）。
 *
 * ⚠ 公开目录**按价位聚合**：一个价位只有一个条目，拿不到"同一价位有几个卖家"。
 * 所以这一页只有「档位数」，没有「家数」——要看家数请去「我的模型」页（那份来自撮合簿）。
 */
import { useMemo, useState } from "react"
import { Loader2, RefreshCw, Search } from "lucide-react"

import { Button } from "@/components/ui/button"
import { cn, fmtPrice } from "@/lib/utils"
import type { MarketSnapshot } from "@/types"

interface Props {
  market: MarketSnapshot | null
  loading: boolean
  onRefresh: (force?: boolean) => void
}

type SortKey = "pct" | "model" | "levels" | "spread" | "rate"

export function MarketBook({ market, loading, onRefresh }: Props) {
  const [q, setQ] = useState("")
  const [sort, setSort] = useState<SortKey>("pct")
  const [onlyFlagged, setOnlyFlagged] = useState(false)

  const rows = useMemo(() => {
    let list = market?.rows ?? []
    if (onlyFlagged) list = list.filter((r) => r.flag)
    if (q.trim()) {
      const s = q.trim().toLowerCase()
      list = list.filter((r) => r.model.toLowerCase().includes(s) || (r.family || "").toLowerCase().includes(s))
    }
    const key = {
      pct: (r: (typeof list)[number]) => -(r.floorPctOff ?? 0), // 折扣大的（便宜的）在前
      model: (r: (typeof list)[number]) => r.model,
      levels: (r: (typeof list)[number]) => -r.levels,
      spread: (r: (typeof list)[number]) => -(r.spreadX ?? 0),
      rate: (r: (typeof list)[number]) => -(r.lastRate ?? 0),
    }[sort]
    return [...list].sort((a, b) => {
      const va = key(a)
      const vb = key(b)
      return typeof va === "string" ? (va as string).localeCompare(vb as string) : (va as number) - (vb as number)
    })
  }, [market, q, sort, onlyFlagged])

  const stats = market?.stats
  const th = (key: SortKey, label: string, align = "text-right") => (
    <th
      scope="col"
      aria-sort={sort === key ? "descending" : "none"}
      className={cn("px-2 py-1.5 font-normal", align)}
    >
      <button
        type="button"
        onClick={() => setSort(key)}
        className={cn("hover:text-foreground", sort === key ? "text-foreground" : "text-muted-foreground")}
      >
        {label}
        {sort === key ? " ↓" : ""}
      </button>
    </th>
  )

  return (
    <section className="flex min-h-0 flex-1 flex-col">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-b border-border bg-card px-3 py-1.5 text-[11px]">
        <div className="relative">
          <Search className="pointer-events-none absolute left-1.5 top-1/2 h-3 w-3 -translate-y-1/2 text-muted-foreground" />
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="搜索模型或家族…"
            type="search"
            name="market-filter"
            autoComplete="off"
            spellCheck={false}
            className="h-6 w-44 rounded-sm border border-input bg-background pl-6 pr-1.5 text-[11px] focus-visible:border-primary"
            aria-label="搜索模型或家族"
          />
        </div>
        <label className="flex cursor-pointer items-center gap-1.5 text-muted-foreground">
          <input
            type="checkbox"
            className="h-3 w-3 accent-[hsl(var(--primary))]"
            checked={onlyFlagged}
            onChange={(e) => setOnlyFlagged(e.target.checked)}
          />
          只看异常挂单（砸价 / 僵尸号）
        </label>

        <span className="ml-auto flex items-center gap-3 text-muted-foreground">
          {stats && (
            <>
              <span>模型 <b className="num text-foreground">{stats.models}</b></span>
              <span className={stats.dump ? "text-warning" : ""}>异常挂单 <b className="num">{stats.dump}</b></span>
            </>
          )}
          {market?.age !== null && market?.age !== undefined && (
            <span className="num">{Math.round(market.age)}s 前</span>
          )}
          <Button
            size="sm"
            variant="outline"
            className="h-6 px-2 text-[11px]"
            onClick={() => onRefresh(true)}
            disabled={loading}
          >
            {loading ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
            刷新
          </Button>
        </span>
      </div>

      {market?.error && (
        <div className="border-b border-border bg-warning/[0.08] px-3 py-1 text-[11px] text-warning">{market.error}</div>
      )}

      <div className="min-h-0 flex-1 overflow-auto">
        <table className="w-full border-separate border-spacing-0 text-[12px]" aria-label="全市场挂单行情">
          <thead className="sticky top-0 z-20">
            <tr className="desk-head text-[10px]">
              {th("model", "模型", "text-left")}
              <th scope="col" className="px-2 py-1.5 text-left font-normal text-muted-foreground">家族</th>
              {th("pct", "最低折扣")}
              {th("levels", "档位数")}
              <th scope="col" className="px-2 py-1.5 text-right font-normal text-muted-foreground">最便宜档</th>
              <th scope="col" className="px-2 py-1.5 text-right font-normal text-muted-foreground">次低</th>
              {th("spread", "价差")}
              {th("rate", "最近成交")}
              <th scope="col" className="px-2 py-1.5 text-right font-normal text-muted-foreground">标记</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.model} className="row-skip border-b border-border/70 hover:bg-accent/50">
                <td className="max-w-[240px] truncate px-2 py-[6px] font-medium" translate="no">{r.model}</td>
                <td className="max-w-[120px] truncate px-2 py-[6px] text-[11px] text-muted-foreground">{r.family || "—"}</td>
                <td className="num px-2 py-[6px] text-right font-semibold">
                  {r.floorPctOff === null ? "—" : `${r.floorPctOff.toFixed(1)}%`}
                </td>
                <td className="num px-2 py-[6px] text-right" title="公开目录里不同价位的个数（已扣掉我那一档）">
                  {r.levels}
                </td>
                <td className="num px-2 py-[6px] text-right text-muted-foreground">${fmtPrice(r.floorIn, 4)}</td>
                <td className="num px-2 py-[6px] text-right text-muted-foreground">
                  {r.secondPctOff === null ? "—" : `${r.secondPctOff.toFixed(1)}%`}
                </td>
                <td className="num px-2 py-[6px] text-right text-muted-foreground">
                  {r.spreadX === null ? "—" : `${r.spreadX}×`}
                </td>
                <td className="num px-2 py-[6px] text-right">
                  {r.lastRatePctOff === null ? (
                    <span className="text-muted-foreground">—</span>
                  ) : (
                    `${r.lastRatePctOff.toFixed(1)}%`
                  )}
                </td>
                <td className="px-2 py-[6px] text-right">
                  {r.flag ? (
                    <span
                      className="rounded-sm border border-warning/50 bg-warning/[0.12] px-1 text-[10px] text-warning"
                      title={r.flag === "dump" ? "最便宜档低于你的恶意砸价线：不跟" : "最便宜档比次低便宜 4 倍以上：疑似僵尸挂单"}
                    >
                      {r.flag === "dump" ? "砸价" : "离群"}
                    </span>
                  ) : (
                    <span className="text-muted-foreground">—</span>
                  )}
                </td>
              </tr>
            ))}
            {rows.length === 0 && (
              <tr>
                <td colSpan={9} className="px-3 py-10 text-center text-[12px] text-muted-foreground">
                  {market?.refreshing || loading ? "正在拉取公开行情…" : "没有匹配的模型"}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      <div className="border-t border-border px-3 py-1 text-[10px] text-muted-foreground">
        最低折扣 = 公开目录里最便宜的那个挂单价（含零星散户）。公开目录**按价位聚合**，
        拿不到「同一价位有几个卖家」，所以这里只显示<b className="text-foreground">档位数</b>；
        要看家数去「我的模型」页（那份来自每个 upstream 的撮合簿）。异常列的两个判据在
        <span className="num"> market.py</span> 里，和「我的决策」用的是同一份。
      </div>
    </section>
  )
}
