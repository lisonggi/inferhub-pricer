import { Fragment, useEffect, useMemo, useState } from "react"
import {
  ChevronDown,
  ChevronRight,
  Loader2,
  PencilLine,
  Play,
  Search,
  SlidersHorizontal,
  Trash2,
  Power,
} from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Switch } from "@/components/ui/switch"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { reasonLabel, reasonTone } from "@/lib/api"
import { fmtPct, fmtPrice } from "@/lib/utils"
import type { Row, Snapshot, Status } from "@/types"

interface Props {
  snap: Snapshot | null
  busy: boolean
  dryRun: boolean
  onRun: () => void
  onPick: (row: Row) => void
  /** 当前的单模型独立上限表（config.model_max_pct_off） */
  modelCaps?: Record<string, number>
  /** 批量把一批模型的最高出价设成同一个值 */
  onSetCaps?: (models: string[], value: number) => Promise<void>
  /** 清除独立上限：给模型名只清这些，不给就一键清掉全部 */
  onClearCaps?: (models: string[]) => Promise<void>
  /** 手动解除系统停手：给模型名只解这些，不给就一键全解 */
  onClearHalt?: (models: string[]) => Promise<void>
  /** 停售 / 恢复竞价（models 为空 = 一键全部；minutes = 停多久，0 = 等我手动恢复） */
  onSetSell?: (models: string[], enabled: boolean, minutes?: number) => Promise<void>
  /** 停售/恢复的后台任务进度（一键全部要发 N 次请求，会显示"正在停售 3/19"） */
  sellJob?: Status["sell"]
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
      <span className={`tabular ${strong ? "text-sm font-semibold" : "text-xs"} ${tone ?? ""}`}>
        {fmtPct(pct)}
      </span>
      {price !== undefined && (
        <span className="tabular text-[10px] text-muted-foreground">${fmtPrice(price)}</span>
      )}
    </div>
  )
}

/** 只在这里才展示"次要信息"：默认折叠，需要时再点开。 */
function Details({ r }: { r: Row }) {
  const items: [string, string][] = [
    ["官方价", `$${fmtPrice(r.official, 4)}`],
    ["最低挂单(含散户)", `${fmtPct(r.floorPctOff)} · $${fmtPrice(r.floor)}`],
    ["市场主力价", `${fmtPct(r.refPctOff)} · $${fmtPrice(r.refPrice)}（${r.refUnits ?? "—"} 家）`],
    ["零星更便宜", `${r.thinUnits ?? 0} 家（跟价机器人/僵尸挂单，不算市场）`],
    ["次低价", `${fmtPct(r.secondPctOff)} · $${fmtPrice(r.second)}`],
    ["最近成交", r.lastSaleAgo == null ? "最近没有" : `${Math.round(r.lastSaleAgo / 60)} 分钟前`],
    ["我的成交", `${r.farmSales ?? 0} 笔 / 30 分钟`],
    ["总供给", `${r.supply ?? "—"} 家（全部档位对手）`],
    ["产能", r.capacityFull ? "吃满（该涨价）" : r.util == null ? "—" : `${Math.round(r.util * 100)}%`],
    ["份额", r.share == null ? "—" : `${(r.share * 100).toFixed(1)}%`],
    ["对手跟降", r.follow == null ? "—" : `${Math.round(r.follow * 100)}%`],
    ["成交速率", r.salesRate == null ? "—" : `${r.salesRate.toFixed(2)} 笔/分钟`],
    ["供给判据", r.myUnitsSource ?? "—"],
    ["我的账号", `能接单 ${r.routable ?? "—"} / 共 ${r.myUnitsTotal ?? "—"}`],
  ]
  return (
    <div className="space-y-1.5 px-3 py-2">
      <div className="flex flex-wrap gap-x-5 gap-y-1">
        {items.map(([k, v]) => (
          <span key={k} className="text-[11px] text-muted-foreground">
            {k}：<span className="text-foreground">{v}</span>
          </span>
        ))}
      </div>
      {r.note && (
        <div className="rounded-md bg-muted/40 p-2 text-[11px] leading-relaxed text-muted-foreground">
          {r.note}
        </div>
      )}
    </div>
  )
}

export function ModelTable({
  snap,
  busy,
  dryRun,
  onRun,
  onPick,
  modelCaps,
  onSetCaps,
  onClearCaps,
  onClearHalt,
  onSetSell,
  sellJob,
}: Props) {
  const [q, setQ] = useState("")
  const [onlyChanges, setOnlyChanges] = useState(false)
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [expanded, setExpanded] = useState<Set<string>>(new Set())
  const [capValue, setCapValue] = useState("99.9")
  const [savingCap, setSavingCap] = useState(false)
  const [clearingHalt, setClearingHalt] = useState(false)
  const [pauseMin, setPauseMin] = useState("3")
  const [sellingOff, setSellingOff] = useState(false)
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000)      // 停售倒计时
    return () => clearInterval(t)
  }, [])
  const running = busy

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

  const capCount = Object.keys(modelCaps ?? {}).length
  const sum = snap?.summary
  // 只统计"真的被最高出价挡住"的（capped），安全层熔断的不算 —— 给它们放开上限没有意义
  const blockedCount = rows.filter((r) => r.capped).length
  const pausedRows = rows.filter((r) => r.modelEnabled === false)
  const pausedCount = pausedRows.length
  const haltedRows = rows.filter((r) => r.reason === "hold_halted")
  /** 把"停多久"的选择变成分钟数：自定义时问一句；取消返回 null（什么都不做）。 */
  const minutesOf = (choice: string): number | null => {
    if (choice !== "custom") return Number(choice)
    const raw = window.prompt("停售多少分钟？（1~1440，0 = 一直停）", "8")
    if (raw === null) return null
    const n = Number(raw)
    if (!Number.isFinite(n) || n < 0) return null
    return Math.round(n)
  }
  const sellOff = async (models: string[], choice = pauseMin) => {
    const minutes = minutesOf(choice)
    if (minutes === null) return
    setSellingOff(true)
    try {
      await onSetSell?.(models, false, minutes)
    } finally {
      setSellingOff(false)
    }
  }
  const sellOn = async (models: string[]) => {
    setSellingOff(true)
    try {
      await onSetSell?.(models, true)
    } finally {
      setSellingOff(false)
    }
  }
  const safetyCount = rows.filter(
    (r) => r.reason === "hold_halted" || r.reason === "hold_budget" ||
      r.reason === "hold_absurd"
  ).length
  const clearHalt = async (models: string[]) => {
    setClearingHalt(true)
    try {
      await onClearHalt?.(models)
    } finally {
      setClearingHalt(false)
    }
  }
  const toggle = (model: string) =>
    setPicked((prev) => {
      const next = new Set(prev)
      if (next.has(model)) next.delete(model)
      else next.add(model)
      return next
    })
  const toggleOpen = (model: string) =>
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(model)) next.delete(model)
      else next.add(model)
      return next
    })

  const runCap = async (fn: () => Promise<void>) => {
    setSavingCap(true)
    try {
      await fn()
    } finally {
      setSavingCap(false)
    }
  }

  return (
    <Card>
      <CardHeader className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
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
              <b>折扣越大越便宜</b>。对手 95.1% / 我 95.2% = 我比他便宜 0.1pp。
              「对手 / 我」是同一档的<b>对手家数</b> vs <b>我的有效供给</b>（我自己的号已剔除）。
              点行尾的箭头看细节。
              {snap?.ts ? (
                <span className="ml-1 text-muted-foreground">
                  · 更新于 {new Date(snap.ts * 1000).toLocaleTimeString()}
                  {running ? "（刷新中）" : "（自动刷新）"}
                </span>
              ) : null}
            </CardDescription>
          </div>
          <div className="flex items-center gap-2">
            <div className="relative">
              <Search className="pointer-events-none absolute left-2 top-2.5 h-3.5 w-3.5 text-muted-foreground" />
              <Input
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder="搜索模型"
                className="h-8 w-40 pl-7 text-xs"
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
        </div>

        {/* 本轮摘要 + 被上限挡住的一键放开 */}
        {sum && (
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
            <span>检查 <b className="text-foreground tabular">{sum.examined}</b></span>
            <span>改价 <b className="text-foreground tabular">{sum.changed}</b></span>
            {!!sum.verified && (
              <span>回读校验 <b className="text-success tabular">{sum.verified}</b></span>
            )}
            {!!sum.mismatch && (
              <span className="text-destructive">不一致 <b className="tabular">{sum.mismatch}</b></span>
            )}
            <span>耗时 <b className="text-foreground tabular">{sum.duration}s</b></span>
            {safetyCount > 0 && (
              <span
                className="flex items-center gap-1.5 text-destructive"
                title="连续往便宜里调 / 今日让价额度用完 / 算出的价格异常：系统自己停手"
              >
                系统自己停手 <b className="tabular">{safetyCount}</b> 个
                {haltedRows.length > 0 && (
                  <button
                    className="rounded-md border border-destructive/40 bg-destructive/10 px-2 py-0.5 text-destructive hover:bg-destructive/20"
                    disabled={clearingHalt}
                    title="把所有模型的停手状态清掉，下一轮立刻恢复改价"
                    onClick={() => void clearHalt([])}
                  >
                    全部解除（{haltedRows.length}）
                  </button>
                )}
              </span>
            )}
            {blockedCount > 0 && (
              <button
                className="ml-auto rounded-md border border-warning/40 bg-warning/10 px-2 py-0.5 text-warning hover:bg-warning/20"
                disabled={savingCap}
                title="这些模型想抬/让价，但被自己的最高出价挡住了"
                onClick={() =>
                  void runCap(async () => {
                    await onSetCaps?.(
                      rows.filter((r) => r.capped).map((r) => r.model),
                      99.9
                    )
                  })
                }
              >
                {blockedCount} 个被最高出价挡住 → 一键设为 99.9%
              </button>
            )}
          </div>
        )}

        {/* 停售 / 恢复：停一会儿等对手的自动程序把价抬回去，再恢复竞价 */}
        <div className="flex flex-wrap items-center gap-2 rounded-lg border bg-muted/30 px-3 py-2">
          <Power className="h-3.5 w-3.5 text-muted-foreground" />
          <span className="text-xs">
            <b>停售 / 恢复</b>：
            <span className="text-muted-foreground">
              {pausedCount === 0
                ? "全部在卖"
                : `${pausedCount} 个已停售（等市场价回升或到点自动恢复）`}
            </span>
          </span>
          <span className="ml-auto flex flex-wrap items-center gap-1.5">
            {sellJob?.state === "running" && (
              <span className="flex items-center gap-1 text-[11px] text-primary">
                <Loader2 className="h-3 w-3 animate-spin" />
                正在{sellJob.enabled ? "恢复" : "停售"} {sellJob.done}/{sellJob.total}…
                <span className="text-muted-foreground">（每个模型 1 次请求）</span>
              </span>
            )}
            <span className="text-[11px] text-muted-foreground">停多久</span>
            <select
              value={pauseMin}
              onChange={(e) => {
                const v = e.target.value
                if (v === "custom") {
                  const minutes = minutesOf("custom")
                  if (minutes !== null) setPauseMin(String(minutes))
                  return
                }
                setPauseMin(v)
              }}
              className="h-8 rounded-md border bg-background px-2 text-xs"
              title="停多久：到点自动恢复；也可以「一直停售」等你手动恢复"
            >
              <option value="1">1 分钟</option>
              <option value="3">3 分钟</option>
              <option value="5">5 分钟</option>
              <option value="0">一直停售</option>
              <option value="custom">自定义…</option>
              {!["0", "1", "3", "5", "custom"].includes(pauseMin) && (
                <option value={pauseMin}>{pauseMin} 分钟（自定义）</option>
              )}
            </select>
            <Button
              size="sm"
              variant="outline"
              disabled={sellingOff || picked.size === 0 || !onSetSell}
              onClick={() => void sellOff([...picked]).then(() => setPicked(new Set()))}
            >
              停售选中（{picked.size}）
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={sellingOff || picked.size === 0 || !onSetSell}
              onClick={() => void sellOn([...picked]).then(() => setPicked(new Set()))}
            >
              恢复选中
            </Button>
            <Button
              size="sm"
              variant="destructive"
              disabled={sellingOff || sellJob?.state === "running" || rows.length === 0 || !onSetSell}
              title="把现在所有在卖的模型全部停售（按上面的时长，到点自动恢复）"
              onClick={() => void sellOff([])}
            >
              <Power className="h-3.5 w-3.5" />
              一键全部停售
            </Button>
            <Button
              size="sm"
              disabled={sellingOff || pausedCount === 0 || !onSetSell}
              title="把所有停售的模型恢复竞价，下一轮按当前市场重新定价"
              onClick={() => void sellOn([])}
            >
              全部恢复
            </Button>
          </span>
        </div>

        {/* 独立上限：批量设置 + 一键清除 */}
        <div className="flex flex-wrap items-center gap-2 rounded-lg border bg-muted/30 px-3 py-2">
          <SlidersHorizontal className="h-3.5 w-3.5 text-muted-foreground" />
          <span className="text-xs">
            <b>最高出价</b>（折扣上限）：
            <span className="text-muted-foreground">
              {capCount === 0
                ? "全部用全局值"
                : `${capCount} 个模型单独设了（其余用全局值）`}
            </span>
          </span>
          {capCount > 0 && (
            <span
              className="max-w-[320px] truncate text-[10px] text-muted-foreground"
              title={Object.entries(modelCaps ?? {})
                .map(([m, v]) => `${m} → ${v}%`)
                .join("\n")}
            >
              {Object.entries(modelCaps ?? {})
                .map(([m, v]) => `${m.replace(/^.*\//, "")} ${v}%`)
                .join("、")}
            </span>
          )}
          <span className="ml-auto flex items-center gap-1.5">
            <span className="text-[11px] text-muted-foreground">
              {picked.size > 0 ? `已选 ${picked.size} 个 →` : "对选中项"}
            </span>
            <Input
              value={capValue}
              onChange={(e) => setCapValue(e.target.value)}
              className="tabular h-8 w-20 text-right text-xs"
              inputMode="decimal"
            />
            <span className="text-[11px] text-muted-foreground">%</span>
            <Button
              size="sm"
              disabled={savingCap || picked.size === 0 || !onSetCaps}
              onClick={() =>
                void runCap(async () => {
                  await onSetCaps?.([...picked], Number(capValue))
                  setPicked(new Set())
                })
              }
            >
              批量设置
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={savingCap || picked.size === 0 || !onClearCaps}
              onClick={() => void runCap(async () => {
                await onClearCaps?.([...picked])
                setPicked(new Set())
              })}
            >
              清除选中
            </Button>
            <Button
              size="sm"
              variant="destructive"
              disabled={savingCap || capCount === 0 || !onClearCaps}
              title="把所有单模型的单独上限全部清掉，回落为全局值"
              onClick={() => void runCap(async () => onClearCaps?.([]))}
            >
              <Trash2 className="h-3.5 w-3.5" />
              一键清除全部
            </Button>
          </span>
        </div>
      </CardHeader>

      <CardContent className="p-0">
        <div className="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead className="w-8" />
                <TableHead className="min-w-[180px]">模型</TableHead>
                <TableHead className="text-right">我的折扣</TableHead>
                <TableHead className="text-right">市场主力价</TableHead>
                <TableHead className="text-center">对手 / 我</TableHead>
                <TableHead className="text-center">上限</TableHead>
                <TableHead>决策</TableHead>
                <TableHead className="text-right">目标</TableHead>
                <TableHead className="w-[72px]" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.length === 0 && (
                <TableRow>
                  <TableCell colSpan={9} className="py-10 text-center text-xs text-muted-foreground">
                    {snap?.ts ? "没有匹配的模型" : "还没有数据，点右上角「运行」抓取一次市场报价"}
                  </TableCell>
                </TableRow>
              )}
              {rows.map((r) => {
                const best = r.myPrice !== null && r.floor !== null && r.myPrice <= r.floor * 1.0005
                const beaten = r.myPrice !== null && r.floor !== null && r.myPrice > r.floor * 1.0005
                const isSel = picked.has(r.model)
                const open = expanded.has(r.model)
                const perModel = r.maxPctOffSource === "model"
                const paused = r.modelEnabled === false
                if (paused) {
                  // 停售期走另一套 UI：看的是**对手**的价，不是我的价
                  const gained = r.pauseGainedPp
                  const left = r.pauseUntil ? Math.max(0, Math.round(r.pauseUntil - now / 1000)) : null
                  const up = gained !== null && gained > 0
                  const down = gained !== null && gained < 0
                  const done = gained !== null && gained >= 0.1 - 1e-9
                  return (
                    <TableRow key={r.model} className="bg-muted/40">
                      <TableCell>
                        <input
                          type="checkbox"
                          checked={isSel}
                          onChange={() => toggle(r.model)}
                          aria-label={`选择 ${r.model}`}
                        />
                      </TableCell>
                      <TableCell className="font-mono text-xs">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="text-muted-foreground">{r.model}</span>
                          <Badge variant="destructive" className="px-1 py-0 text-[10px]">
                            已停售
                          </Badge>
                        </div>
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        <span className="text-[10px]">停售中，不显示我的价（恢复了重新定价）</span>
                      </TableCell>
                      <TableCell className="text-right">
                        <Off pct={r.refPctOff} price={r.refPrice} />
                        <span className="text-[10px] text-muted-foreground">
                          对手主力价 · {r.refUnits ?? "—"} 家
                        </span>
                      </TableCell>
                      <TableCell className="text-right">
                        {r.floorPctOff !== null ? (
                          <Off pct={r.floorPctOff} price={r.floor} />
                        ) : (
                          <span className="text-xs text-muted-foreground">—</span>
                        )}
                        <span className="text-[10px] text-muted-foreground">全市场最低</span>
                      </TableCell>
                      <TableCell>
                        <div className="flex flex-col gap-0.5 text-[11px] leading-tight">
                          <span
                            className={
                              up ? "text-success" : down ? "text-destructive" : "text-muted-foreground"
                            }
                            title="停售之后市场主力价的变化（对手的自动程序有没有把价抬回去）"
                          >
                            {gained === null
                              ? "还没读到市场价"
                              : up
                                ? `↑ 回升 ${gained.toFixed(1)}pp`
                                : down
                                  ? `↓ 又跌了 ${Math.abs(gained).toFixed(1)}pp`
                                  : "→ 没动"}
                            {r.pauseRefPct !== null && (
                              <span className="text-muted-foreground">
                                {" "}
                                （停售时 {fmtPct(r.pauseRefPct)}
                                {r.refPctOff !== null ? ` → 现在 ${fmtPct(r.refPctOff)}` : ""}）
                              </span>
                            )}
                          </span>
                          <span className="text-[10px] text-muted-foreground">
                            {done
                              ? "已回升够 → 正在自动恢复竞价"
                              : `回升一格（0.1pp）就自动恢复${
                                  r.pauseNeedPp !== null ? `，还差 ${r.pauseNeedPp.toFixed(1)}pp` : ""
                                }`}
                          </span>
                        </div>
                      </TableCell>
                      <TableCell className="text-xs">
                        <div className="flex flex-col gap-1">
                          {left !== null ? (
                            <span className="text-muted-foreground">
                              {left > 0
                                ? `还有 ${Math.floor(left / 60)} 分 ${left % 60} 秒到点恢复`
                                : "到点即可恢复"}
                            </span>
                          ) : (
                            <span className="text-muted-foreground">等你手动恢复</span>
                          )}
                          <button
                            className="w-fit rounded-md border border-primary/40 bg-primary/10 px-2 py-0.5 text-[10px] text-primary hover:bg-primary/20 disabled:opacity-50"
                            disabled={sellingOff}
                            title="不等了，立刻恢复竞价（马上按当前市场重新定价）"
                            onClick={() => void sellOn([r.model])}
                          >
                            立即恢复
                          </button>
                        </div>
                      </TableCell>
                      <TableCell className="text-right text-[10px] text-muted-foreground">
                        停售中
                      </TableCell>
                      <TableCell />
                    </TableRow>
                  )
                }
                return (
                  <Fragment key={r.model}>
                    <TableRow
                      className={
                        r.action === "set"
                          ? "bg-primary/[0.04]"
                          : isSel
                            ? "bg-accent/40"
                            : undefined
                      }
                    >
                      <TableCell>
                        <input
                          type="checkbox"
                          checked={isSel}
                          onChange={() => toggle(r.model)}
                          aria-label={`选择 ${r.model}`}
                        />
                      </TableCell>
                      <TableCell className="font-mono text-xs">
                        <div className="flex items-center gap-1.5">
                          {r.model}
                          {best && (
                            <Badge variant="success" className="px-1 py-0 text-[10px]">
                              最低
                            </Badge>
                          )}
                          {beaten && (
                            <Badge variant="warning" className="px-1 py-0 text-[10px]">
                              被压价
                            </Badge>
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="text-right">
                        <Off pct={r.myPctOff} price={r.myPrice} strong />
                      </TableCell>
                      <TableCell className="text-right">
                        <div
                          className="flex flex-col items-end leading-tight"
                          title={
                            (r.thinUnits ?? 0) > 0
                              ? `主力档 ${r.refUnits ?? "—"} 家；另有 ${r.thinUnits} 家零星挂单更便宜（不作为定价参照）`
                              : `主力档 ${r.refUnits ?? "—"} 家`
                          }
                        >
                          <Off pct={r.refPctOff ?? r.floorPctOff} price={r.refPrice ?? r.floor} />
                          {(r.thinUnits ?? 0) > 0 && (
                            <span className="text-[10px] text-muted-foreground">
                              +{r.thinUnits} 家散户更便宜
                            </span>
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="text-center">
                        <span className="tabular text-xs">
                          <span
                            className={r.rivalHeavy ? "font-semibold text-warning" : "text-muted-foreground"}
                            title={`同一档有 ${r.rivalUnits ?? "—"} 个对手在卖（我自己的号已剔除）`}
                          >
                            {r.rivalUnits ?? "—"}
                          </span>
                          <span className="text-muted-foreground/50"> / </span>
                          <span className="text-primary" title={r.myUnitsSource ?? ""}>
                            {r.myUnitsSource === "no-book" ? "0" : (r.myUnits ?? "—")}
                          </span>
                        </span>
                      </TableCell>
                      <TableCell className="text-center">
                        <button
                          className="inline-flex flex-col items-center leading-tight hover:underline"
                          title={
                            perModel
                              ? "这个模型单独设了上限（点开可改）"
                              : "用的是全局上限（点开可单独设）"
                          }
                          onClick={() => onPick(r)}
                        >
                          <span
                            className={`tabular text-xs ${perModel ? "font-semibold text-primary" : "text-muted-foreground"}`}
                          >
                            {r.maxPctOff == null ? "—" : `${fmtPct(r.maxPctOff)}`}
                          </span>
                          <span className="text-[10px] text-muted-foreground">
                            {perModel ? "单模型" : "全局"}
                          </span>
                        </button>
                      </TableCell>
                      <TableCell>
                        <div className="flex flex-col gap-0.5">
                          <Badge
                            variant={reasonTone(r.reason, r.capped)}
                            className="w-fit max-w-[15rem] truncate"
                            title={`${r.reasonText || reasonLabel(r.reason)}（${r.reason}）`}
                          >
                            {r.reasonText || reasonLabel(r.reason)}
                          </Badge>
                          {r.modelEnabled === false ? (
                            <button
                              className="w-fit text-[10px] text-primary underline-offset-2 hover:underline disabled:opacity-50"
                              disabled={sellingOff}
                              title="恢复竞价：下一轮按当前市场重新定价"
                              onClick={() => void sellOn([r.model])}
                            >
                              恢复这个
                            </button>
                          ) : (
                            <select
                              value=""
                              disabled={sellingOff}
                              title="停售这个模型（平台层真的关掉，不派单）：选停多久"
                              className="w-fit rounded border border-border bg-background px-1 py-0 text-[10px] text-muted-foreground hover:text-destructive disabled:opacity-50"
                              onChange={(e) => {
                                const v = e.target.value
                                e.target.value = ""
                                if (v) void sellOff([r.model], v)
                              }}
                            >
                              <option value="">停售…</option>
                              <option value="1">停 1 分钟</option>
                              <option value="3">停 3 分钟</option>
                              <option value="5">停 5 分钟</option>
                              <option value="0">一直停售</option>
                              <option value="custom">自定义…</option>
                            </select>
                          )}
                          {r.reason === "hold_halted" && (
                            <button
                              className="w-fit text-[10px] text-destructive underline-offset-2 hover:underline disabled:opacity-50"
                              disabled={clearingHalt}
                              title="只解除这个模型的停手"
                              onClick={() => void clearHalt([r.model])}
                            >
                              解除这个
                            </button>
                          )}
                          {r.written && (
                            <span className="text-[10px] text-success">
                              已下发{r.prevPctOff != null ? `（${fmtPct(r.prevPctOff)} → ${fmtPct(r.targetPctOff)}）` : ""}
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
                          </div>
                        ) : (
                          <span className="text-muted-foreground">—</span>
                        )}
                      </TableCell>
                      <TableCell className="text-right">
                        <div className="flex items-center justify-end gap-1">
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-7 w-7 p-0"
                            title="看细节"
                            onClick={() => toggleOpen(r.model)}
                          >
                            {open ? (
                              <ChevronDown className="h-3.5 w-3.5" />
                            ) : (
                              <ChevronRight className="h-3.5 w-3.5" />
                            )}
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-7 w-7 p-0"
                            title="改折扣 / 改这个模型的上限"
                            onClick={() => onPick(r)}
                          >
                            <PencilLine className="h-3.5 w-3.5" />
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                    {open && (
                      <TableRow className="hover:bg-transparent">
                        <TableCell colSpan={9} className="p-0">
                          <Details r={r} />
                        </TableCell>
                      </TableRow>
                    )}
                  </Fragment>
                )
              })}
            </TableBody>
          </Table>
        </div>
      </CardContent>
    </Card>
  )
}
