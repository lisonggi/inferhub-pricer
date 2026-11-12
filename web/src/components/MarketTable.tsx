import { useMemo, useState } from "react"
import { Loader2, RefreshCw, Search, TriangleAlert } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { fmtPct, fmtPrice } from "@/lib/utils"
import type { MarketSnapshot } from "@/types"

interface Props {
  market: MarketSnapshot | null
  loading: boolean
  onRefresh: (force?: boolean) => void
}

type SortKey = "model" | "pct" | "depth" | "spread" | "rate"

function Off({ pct, price, strong }: { pct: number | null; price: number | null; strong?: boolean }) {
  return (
    <div className="flex flex-col items-end leading-tight">
      <span className={`tabular ${strong ? "text-sm font-semibold" : "text-xs"}`}>{fmtPct(pct)}</span>
      <span className="tabular text-[10px] text-muted-foreground">${fmtPrice(price)}</span>
    </div>
  )
}

export function MarketTable({ market, loading, onRefresh }: Props) {
  const [q, setQ] = useState("")
  const [sort, setSort] = useState<SortKey>("depth")

  const rows = useMemo(() => {
    let list = market?.rows ?? []
    if (q.trim()) {
      const s = q.trim().toLowerCase()
      list = list.filter((r) => r.model.toLowerCase().includes(s) || r.family.toLowerCase().includes(s))
    }
    const copy = [...list]
    copy.sort((a, b) => {
      switch (sort) {
        case "pct":
          return (b.floorPctOff ?? -1) - (a.floorPctOff ?? -1)
        case "depth":
          return b.supply - a.supply || a.model.localeCompare(b.model)
        case "spread":
          return (b.spreadX ?? 0) - (a.spreadX ?? 0)
        case "rate":
          return (b.lastRatePctOff ?? -1) - (a.lastRatePctOff ?? -1)
        default:
          return a.model.localeCompare(b.model)
      }
    })
    return copy
  }, [market, q, sort])

  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0 gap-3">
        <div>
          <CardTitle className="flex items-center gap-2 text-sm">
            全市场行情
            <Badge variant="success" className="px-1.5 py-0 text-[10px]">真实·公开数据</Badge>
          </CardTitle>
          <CardDescription className="text-xs">
            折扣为主、价格为辅（/api/market + api.inferhub.dev/v1/models 免鉴权）
            {market?.refreshing
              ? " · 后台刷新中…"
              : market?.age !== null && market?.age !== undefined
                ? ` · ${Math.round(market.age)} 秒前更新`
                : ""}
          </CardDescription>
        </div>
        <div className="flex items-center gap-2">
          <div className="relative">
            <Search className="pointer-events-none absolute left-2 top-2.5 h-3.5 w-3.5 text-muted-foreground" />
            <Input
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="搜索模型 / 家族"
              className="h-8 w-44 pl-7 text-xs"
            />
          </div>
          <Select value={sort} onValueChange={(v) => setSort(v as SortKey)}>
            <SelectTrigger className="h-8 w-32 text-xs">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="pct">折扣最深</SelectItem>
              <SelectItem value="depth">卖家最多</SelectItem>
              <SelectItem value="spread">价差最大</SelectItem>
              <SelectItem value="rate">成交价最高</SelectItem>
              <SelectItem value="model">按模型名</SelectItem>
            </SelectContent>
          </Select>
          <Button size="sm" variant="outline" onClick={() => onRefresh(true)} disabled={loading}>
            {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            刷新行情
          </Button>
        </div>
      </CardHeader>
      <CardContent className="p-0">
        {market?.error && (
          <div className="border-b border-warning/40 bg-warning/10 px-3 py-2 text-[11px] text-warning">
            {market.error}
          </div>
        )}
        <div className="max-h-[560px] overflow-auto">
          <Table>
            <TableHeader className="sticky top-0 z-10 bg-card">
              <TableRow className="hover:bg-transparent">
                <TableHead className="min-w-[200px]">模型</TableHead>
                <TableHead>家族</TableHead>
                <TableHead className="text-right">官方 in/out</TableHead>
                <TableHead className="text-right">最低价折扣</TableHead>
                <TableHead className="text-center">对手供给</TableHead>
                <TableHead className="text-center">我的供给</TableHead>
                <TableHead className="text-center">总供给</TableHead>
                <TableHead className="text-right">次低折扣</TableHead>
                <TableHead className="text-center">价差</TableHead>
                <TableHead className="text-right">最近成交</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.length === 0 && (
                <TableRow>
                  <TableCell colSpan={10} className="py-10 text-center text-xs text-muted-foreground">
                    {loading || market?.refreshing
                      ? "正在拉取真实行情（首次约 10~30 秒，之后走缓存）…"
                      : market?.error
                        ? `拉取失败：${market.error}（15 秒后自动重试）`
                        : "无数据"}
                  </TableCell>
                </TableRow>
              )}
              {rows.map((r) => (
                <TableRow key={r.model}>
                  <TableCell className="font-mono text-xs">
                    <div className="flex items-center gap-1.5">
                      {r.model}
                      {r.flag === "dump" && (
                        <Badge variant="destructive" className="gap-0.5 px-1 py-0 text-[10px]">
                          <TriangleAlert className="h-2.5 w-2.5" />
                          疑似砸价
                        </Badge>
                      )}
                      {r.flag === "outlier" && (
                        <Badge variant="warning" className="px-1 py-0 text-[10px]">离群挂单</Badge>
                      )}
                    </div>
                  </TableCell>
                  <TableCell className="text-xs text-muted-foreground">{r.family}</TableCell>
                  <TableCell className="tabular text-right text-[11px] text-muted-foreground">
                    ${fmtPrice(r.officialIn, 4)} / ${fmtPrice(r.officialOut, 4)}
                  </TableCell>
                  <TableCell className="text-right">
                    <span className={(r.floorPctOff ?? 0) > 95 ? "text-warning" : ""}>
                      <Off pct={r.floorPctOff} price={r.floorIn} strong />
                    </span>
                  </TableCell>
                  <TableCell className="text-center">
                    <span
                      className={`tabular text-xs ${
                        r.floorUnits > 3 ? "font-semibold text-warning" : "text-muted-foreground"
                      }`}
                      title={
                        r.mineRemoved
                          ? `最低价那一档上有 ${r.floorUnits} 家对手在卖（已剔除你自己的 ${r.mineRemoved} 个账号）`
                          : `最低价那一档上有 ${r.floorUnits} 家在卖（还没跑过一轮、定位不到你的报价时，这里可能含你自己）`
                      }
                    >
                      {r.floorUnits}
                    </span>
                  </TableCell>
                  <TableCell className="tabular text-center text-xs text-primary">
                    {r.myUnits ?? "—"}
                  </TableCell>
                  <TableCell className="tabular text-center text-xs text-muted-foreground">
                    {r.supply}
                  </TableCell>
                  <TableCell className="text-right">
                    <Off pct={r.secondPctOff} price={r.second} />
                  </TableCell>
                  <TableCell className="tabular text-center text-xs text-muted-foreground">
                    {r.spreadX !== null ? `${r.spreadX}×` : "—"}
                  </TableCell>
                  <TableCell className="text-right">
                    <Off pct={r.lastRatePctOff} price={r.lastRate} />
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
        <div className="flex items-center justify-between border-t px-3 py-2 text-[11px] text-muted-foreground">
          <span>
            共 {market?.rows.length ?? 0} 个有供给的模型 · 最低价档对手 &gt;3 家的 {market?.stats.tierGt1 ?? 0} 个 ·
            疑似砸价 {market?.stats.dump ?? 0} 个
          </span>
          <span>对手供给 = 最低价那一档的**对手**家数（跑过一轮后已剔除你自己的账号）；我的供给 = 你在该模型上的账号数</span>
        </div>
      </CardContent>
    </Card>
  )
}
