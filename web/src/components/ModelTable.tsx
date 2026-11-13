import { useMemo, useState } from "react"
import { Loader2, PencilLine, Play, Search } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Switch } from "@/components/ui/switch"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { reasonLabel, reasonTone } from "@/lib/api"
import { fmtPct, fmtPrice } from "@/lib/utils"
import type { Row, Snapshot } from "@/types"

interface Props {
  snap: Snapshot | null
  busy: boolean
  dryRun: boolean
  onRun: () => void
  onPick: (row: Row) => void
}

/** 折扣是主角：大字显示百分比，价格缩成一行小字。 */
function Off({
  pct,
  price,
  strong,
  tone,
}: {
  pct: number | null
  price?: number | null
  strong?: boolean
  tone?: string
}) {
  return (
    <div className="flex flex-col items-end leading-tight">
      <span className={`tabular ${strong ? "text-sm font-semibold" : "text-xs"} ${tone ?? ""}`}>{fmtPct(pct)}</span>
      {price !== undefined && (
        <span className="tabular text-[10px] text-muted-foreground">${fmtPrice(price)}</span>
      )}
    </div>
  )
}

/** 我的有效供给这一格的说明：数 + 判据（撮合簿里我这一档 / 最近有没有成交）。 */
function supplyTitle(r: Row): string {
  const book =
    r.myUnitsSource === "no-book"
      ? `我 0 家：我的价已经比公开最低价还便宜，但撮合簿里连我这一档都没有` +
        `（连续 ${r.unlistedRounds ?? 0} 轮）→ 平台没把我的卖单挂出去，` +
        `这个模型我没有能接单的账号（不是价格问题）。因此不追价，只停在最低价下方一格；` +
        `额度刷新 / 新增账号后会自动恢复比价。`
      : r.myUnitsSource === "measured"
        ? `我 ${r.myUnits ?? "—"} 家：双向差分实测（我改一次价，旧档少了几家 = 新档多了几家，` +
          `两条等式相等才采信）→ 这是最准的口径，平台没有按模型的供给字段`
        : r.myUnitsSource === "sold"
          ? `我 ${r.myUnits ?? "—"} 家：最近成交过` +
            `（${r.lastSaleAgo == null ? "刚刚" : `${Math.max(1, Math.round((r.lastSaleAgo ?? 0) / 60))} 分钟前`}，` +
            `最近共 ${r.farmSales ?? 0} 笔）→ 供给有效（但成交不能证明"有几家"，所以数字取 min(该档家数, 能接单数)）`
          : `我 ${r.myUnits ?? "—"} 家：按能接单账号估算；撮合簿里我这一档一共 ${(r.rivalUnits ?? 0) + (r.myUnits ?? 0)} 家` +
            `（含我的账号）—— 还没量出来，所以只敢剔掉自己 1 家，绝不把整档当成我的`
  const signals = [
    r.capacityFull ? "产能吃满（有号被抽干 / 额度见底）→ 该涨价" : "",
    r.util != null ? `产能利用率 ${Math.round(r.util * 100)}%` : "",
    r.share != null ? `份额 ${Math.round(r.share * 100)}%` : "",
    r.follow != null ? `对手跟降倾向 ${Math.round(r.follow * 100)}%` : "",
    r.salesRate != null ? `成交速率 ${r.salesRate.toFixed(2)} 笔/分钟` : "",
    r.trial ? "有降价试次正在观察" : "",
  ].filter(Boolean).join("；")
  return `${book}。${signals ? `在线统计：${signals}。` : ""}参考：upstream 级 ${r.myModelEnabled ?? "—"} 个账号启用、` +
    `当前能接单 ${r.routable ?? "—"} 个、共 ${r.myUnitsTotal ?? "—"} 个账号` +
    `（enabledProviderCount 是 upstream 级口径，21 个模型都一样，不能按模型用）`
}

/** 我的折扣 - 对手折扣：正 = 我便宜几格，负 = 我贵几格。 */
function Gap({ mine, rival }: { mine: number | null; rival: number | null }) {
  if (mine === null || rival === null) return <span className="text-muted-foreground">—</span>
  const d = mine - rival
  if (Math.abs(d) < 0.05) {
    return <span className="tabular text-xs text-muted-foreground">同价</span>
  }
  const cheaper = d > 0
  return (
    <span className={`tabular text-xs font-medium ${cheaper ? "text-success" : "text-warning"}`}>
      {cheaper ? "便宜" : "贵"} {Math.abs(d).toFixed(1)}pp
    </span>
  )
}

export function ModelTable({ snap, busy, dryRun, onRun, onPick }: Props) {
  const [q, setQ] = useState("")
  const [onlyChanges, setOnlyChanges] = useState(false)

  const rows = useMemo(() => {
    let list = snap?.rows ?? []
    if (onlyChanges) list = list.filter((r) => r.action === "set")
    if (q.trim()) {
      const s = q.trim().toLowerCase()
      list = list.filter((r) => r.model.toLowerCase().includes(s))
    }
    return [...list].sort((a, b) =>
      a.action === b.action ? a.model.localeCompare(b.model) : a.action === "set" ? -1 : 1
    )
  }, [snap, q, onlyChanges])

  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0 gap-3">
        <div>
          <CardTitle className="text-sm">
            我的挂单 vs 市场最低价
            {snap?.partial && (
              <Badge variant="secondary" className="ml-2 px-1.5 py-0 text-[10px]">
                更新中 {snap.rows.length} 个
              </Badge>
            )}
          </CardTitle>
          <CardDescription className="text-xs">
            全部用<b>折扣（pctOff）</b>看：数值越大越便宜。例如对手 95.1%、我 95.2%，就是“我比他便宜 0.1pp”。
            「对手 / 我」= 最低价那一档的<b>对手家数</b> ÷ <b>我的有效供给</b>（你自己的账号已剔除，
            且只算这个模型上真能卖的账号）。数量差不多就同价，对手明显更多才让一格。
          </CardDescription>
        </div>
        <div className="flex items-center gap-2">
          <div className="relative">
            <Search className="pointer-events-none absolute left-2 top-2.5 h-3.5 w-3.5 text-muted-foreground" />
            <Input
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="搜索模型，如 cbcn/"
              className="h-8 w-44 pl-7 text-xs"
            />
          </div>
          <label className="flex items-center gap-1.5 whitespace-nowrap text-[11px] text-muted-foreground">
            只看需调整
            <Switch checked={onlyChanges} onCheckedChange={setOnlyChanges} />
          </label>
          <Button size="sm" variant="outline" onClick={onRun} disabled={busy}>
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
            {dryRun ? "演练" : "运行"}
          </Button>
        </div>
      </CardHeader>
      <CardContent className="p-0">
        <div className="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead className="min-w-[200px]">模型</TableHead>
                <TableHead className="text-right">对手（最低价）</TableHead>
                <TableHead className="text-right">我的出价</TableHead>
                <TableHead className="text-right">差额</TableHead>
                <TableHead className="text-center">对手 / 我（供给）</TableHead>
                <TableHead className="text-center">总供给</TableHead>
                <TableHead className="text-right">次低</TableHead>
                <TableHead className="text-right">最近成交</TableHead>
                <TableHead>决策</TableHead>
                <TableHead className="text-right">目标折扣</TableHead>
                <TableHead className="w-[56px]" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.length === 0 && (
                <TableRow>
                  <TableCell colSpan={11} className="py-10 text-center text-xs text-muted-foreground">
                    {snap?.ts ? "没有匹配的模型" : "还没有数据，点右上角「跑一轮」抓取一次市场报价"}
                  </TableCell>
                </TableRow>
              )}
              {rows.map((r) => {
                const best = r.myPrice !== null && r.floor !== null && r.myPrice <= r.floor * 1.0005
                const beaten = r.myPrice !== null && r.floor !== null && r.myPrice > r.floor * 1.0005
                return (
                  <TableRow key={r.model} className={r.action === "set" ? "bg-primary/[0.04]" : undefined}>
                    <TableCell className="font-mono text-xs">
                      <div className="flex items-center gap-1.5">
                        {r.model}
                        {best && <Badge variant="success" className="px-1 py-0 text-[10px]">最低</Badge>}
                        {beaten && <Badge variant="warning" className="px-1 py-0 text-[10px]">被压价</Badge>}
                      </div>
                      <div className="tabular text-[10px] text-muted-foreground">
                        官方 ${fmtPrice(r.official, 4)}
                      </div>
                    </TableCell>
                    <TableCell className="text-right">
                      <Off pct={r.floorPctOff} price={r.floor} strong />
                    </TableCell>
                    <TableCell className="text-right">
                      <Off pct={r.myPctOff} price={r.myPrice} strong />
                    </TableCell>
                    <TableCell className="text-right">
                      <Gap mine={r.myPctOff} rival={r.floorPctOff} />
                    </TableCell>
                    <TableCell className="text-center">
                      <div className="flex flex-col items-center leading-tight">
                        <span className="tabular text-xs">
                          <span
                            className={r.rivalHeavy ? "font-semibold text-warning" : "text-muted-foreground"}
                            title={`最低价那一档有 ${r.rivalUnits ?? "—"} 家「对手」在卖（你自己的账号已经剔除了）`}
                          >
                            {r.rivalUnits ?? "—"}
                          </span>
                          <span className="text-muted-foreground/50"> / </span>
                          <span
                            className="text-primary"
                            title={supplyTitle(r)}
                          >
                            {r.myUnitsSource === "no-book" ? "0（没挂出去）" : (r.myUnits ?? "—")}
                          </span>
                        </span>
                        <span className="tabular text-[10px] text-muted-foreground">
                          {r.rivalOver != null ? `${r.rivalOver.toFixed(2)}×` : "—"}
                          {r.rivalHeavy ? " 让价" : " 同价"}
                        </span>
                      </div>
                    </TableCell>
                    <TableCell className="tabular text-center text-xs text-muted-foreground">
                      {r.supply ?? "—"}
                    </TableCell>
                    <TableCell className="text-right">
                      <Off pct={r.secondPctOff} price={r.second} />
                    </TableCell>
                    <TableCell className="text-right">
                      <Off pct={r.lastRatePctOff} price={r.lastRate} />
                    </TableCell>
                    <TableCell>
                      <div className="flex flex-col gap-0.5">
                        <Badge variant={reasonTone(r.reason, r.capped)} className="w-fit">
                          {reasonLabel(r.reason)}
                        </Badge>
                        {r.note && (
                          <span
                            className="max-w-[220px] truncate text-[10px] text-muted-foreground"
                            title={r.note}
                          >
                            {r.note}
                          </span>
                        )}
                      </div>
                    </TableCell>
                    <TableCell className="text-right">
                      {r.targetPctOff !== null ? (
                        <div className="flex flex-col items-end leading-tight">
                          <span className="tabular text-sm font-semibold">{fmtPct(r.targetPctOff)}</span>
                          <span className="tabular text-[10px] text-muted-foreground">
                            ${fmtPrice(r.targetPrice)}
                            {r.deltaPp ? ` · ${r.deltaPp > 0 ? "+" : ""}${r.deltaPp}pp` : ""}
                          </span>
                          {r.written ? (
                            <span className="text-[10px] text-success" title="已经下发到平台，回读会再校验一次">
                              已下发
                              {r.prevPctOff != null ? `（${fmtPct(r.prevPctOff)} → ${fmtPct(r.targetPctOff)}）` : ""}
                            </span>
                          ) : r.capped ? (
                            <span
                              className="text-[10px] text-warning"
                              title="你的 max_pct_off / 底价挡住了：想再便宜就得放宽阈值"
                            >
                              阈值挡住
                            </span>
                          ) : null}
                        </div>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </TableCell>
                    <TableCell className="text-right">
                      <Button size="sm" variant="ghost" className="h-7 px-2" onClick={() => onPick(r)}>
                        <PencilLine className="h-3.5 w-3.5" />
                      </Button>
                    </TableCell>
                  </TableRow>
                )
              })}
            </TableBody>
          </Table>
        </div>
      </CardContent>
    </Card>
  )
}
