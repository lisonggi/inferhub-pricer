/**
 * 挂单与决策：一屏看完「我在每个模型的价、相对市场主力在哪、系统想干什么」。
 *
 * 一行 30px。首列模型与"我"粘在左边（横向滚动也不丢上下文），其余按信息密度排。
 * 停售的行走另一套走法：不显示我的价，显示对手行情、回升进度、剩余时间与「立即恢复」。
 */
import { useEffect, useMemo, useState } from "react"
import { Loader2, Power, Search } from "lucide-react"

import { PriceRuler } from "@/components/PriceRuler"
import { Button } from "@/components/ui/button"
import { cn, fmtPct, fmtPrice } from "@/lib/utils"
import type { Row, Snapshot, Status } from "@/types"

interface Props {
  snap: Snapshot | null
  busy: boolean
  dryRun: boolean
  selected: string | null
  onSelect: (row: Row) => void
  modelCaps: Record<string, number>
  onOpenPrice: (row: Row) => void
  onSetCaps: (models: string[], value: number) => Promise<void>
  onClearCaps: (models: string[]) => Promise<void>
  onClearHalt: (models: string[]) => Promise<void>
  onSetSell: (models: string[], enabled: boolean, minutes?: number) => Promise<void>
  sellJob?: Status["sell"]
}

/** 决策理由：颜色只从 reasonKind 推导，不看原因码（前端不抄后端枚举）。 */
function KindTag({ kind, deltaPp }: { kind: Row["reasonKind"]; deltaPp: number | null }) {
  const cls =
    kind === "safety" || kind === "paused"
      ? "border-destructive/50 bg-destructive/[0.12] text-destructive"
      : kind === "capped"
        ? "border-warning/50 bg-warning/[0.12] text-warning"
        : kind === "action"
          ? (deltaPp ?? 0) > 0
            ? "border-destructive/40 bg-destructive/10 text-down"
            : "border-success/40 bg-success/10 text-up"
          : "border-border bg-muted text-muted-foreground"
  return <span className={cn("shrink-0 rounded-sm border px-1 py-px text-[10px]", cls)}>
    {kind === "action" ? "改价" : kind === "safety" ? "停手" : kind === "paused" ? "停售" : kind === "capped" ? "卡上限" : "不动"}
  </span>
}

function Num({ children, strong, tone }: { children: React.ReactNode; strong?: boolean; tone?: string }) {
  return (
    <span className={cn("num block text-right leading-tight", strong ? "text-[13px] font-semibold" : "text-[12px]", tone)}>
      {children}
    </span>
  )
}

function PauseCell({ r, now, onResume, busy }: { r: Row; now: number; onResume: () => void; busy: boolean }) {
  const left = r.pauseUntil ? Math.max(0, Math.round(r.pauseUntil - now / 1000)) : null
  const gained = r.pauseGainedPp
  const ready = r.pauseReady === true
  return (
    <div className="flex items-center gap-2 text-[11px]">
      <span className="rounded-sm border border-destructive/50 bg-destructive/[0.12] px-1 py-px text-[10px] text-destructive">
        停售
      </span>
      <span className={cn("num", ready ? "text-up" : "text-muted-foreground")}>
        {gained === null
          ? "等行情"
          : ready
            ? `回升 ${gained.toFixed(1)}pp · 恢复中`
            : gained > 0
              ? `回升 ${gained.toFixed(1)}pp · 还差 ${(r.pauseNeedPp ?? 0).toFixed(1)}pp`
              : gained < 0
                ? `又跌 ${Math.abs(gained).toFixed(1)}pp`
                : "没动"}
      </span>
      <span className="num text-muted-foreground">
        {left === null ? "一直停" : `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`}
      </span>
      <button
        type="button"
        onClick={onResume}
        disabled={busy}
        className="rounded-sm border border-border px-1.5 py-px text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary disabled:opacity-50"
        title="立刻恢复竞价（下一轮按当前市场重新定价）"
      >
        立即恢复
      </button>
    </div>
  )
}

export function DeskTable(props: Props) {
  const { snap, busy, dryRun, selected, modelCaps, sellJob } = props
  const [q, setQ] = useState("")
  const [onlyChanges, setOnlyChanges] = useState(false)
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [capValue, setCapValue] = useState("99.9")
  const [pauseMin, setPauseMin] = useState("3")
  const [working, setWorking] = useState(false)
  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(t)
  }, [])

  const rows = useMemo(() => {
    let list = snap?.rows ?? []
    if (onlyChanges) list = list.filter((r) => r.action === "set")
    if (q.trim()) {
      const s = q.trim().toLowerCase()
      list = list.filter((r) => r.model.toLowerCase().includes(s))
    }
    // 需调整的排前面（要动手的先看见），其余按模型名
    return [...list].sort((a, b) =>
      a.action === b.action ? a.model.localeCompare(b.model) : a.action === "set" ? -1 : 1
    )
  }, [snap, q, onlyChanges])

  // 快照换了以后，已经不存在的模型自动从选择里掉出去（渲染期派生，不用 effect）
  const liveModels = useMemo(() => new Set((snap?.rows ?? []).map((r) => r.model)), [snap])
  const chosen = useMemo(
    () => new Set([...picked].filter((m) => liveModels.has(m))),
    [picked, liveModels]
  )

  const pausedCount = rows.filter((r) => r.modelEnabled === false).length
  const haltCount = rows.filter((r) => r.reasonKind === "safety").length
  const cappedRows = rows.filter((r) => r.capped)
  const sum = snap?.summary
  const capCount = Object.keys(modelCaps ?? {}).length

  const toggle = (model: string) =>
    setPicked((prev) => {
      const next = new Set(prev)
      if (next.has(model)) next.delete(model)
      else next.add(model)
      return next
    })

  const allPicked = rows.length > 0 && chosen.size === rows.length

  const run = async (fn: () => Promise<void>) => {
    setWorking(true)
    try {
      await fn()
    } finally {
      setWorking(false)
    }
  }

  const minutes = (): number | null => {
    if (pauseMin !== "custom") return Number(pauseMin)
    const raw = window.prompt("停售多少分钟？0 = 一直停（只能手动恢复）", "8")
    if (raw === null) return null
    const n = Number(raw)
    if (!Number.isFinite(n) || n < 0) return null
    return Math.round(n)
  }

  const sell = (models: string[], choice = pauseMin) =>
    run(async () => {
      const m = choice === pauseMin ? minutes() : Number(choice)
      if (m === null) return
      await props.onSetSell(models, false, m)
      setPicked(new Set())
    })

  const locked = busy || working || sellJob?.state === "running"

  return (
    <section className="flex min-h-0 flex-1 flex-col">
      {/* 工具条：搜索 + 批量动作。都做成一条控台，不堆卡片。 */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-b border-border bg-card px-3 py-1.5 text-[11px]">
        <div className="relative">
          <Search className="pointer-events-none absolute left-1.5 top-1/2 h-3 w-3 -translate-y-1/2 text-muted-foreground" />
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="搜索模型"
            className="h-6 w-36 rounded-sm border border-input bg-background pl-6 pr-1.5 text-[11px] outline-none focus-visible:border-primary"
            aria-label="搜索模型"
          />
        </div>
        <label className="flex cursor-pointer items-center gap-1.5 text-muted-foreground">
          <input
            type="checkbox"
            className="h-3 w-3 accent-[hsl(var(--primary))]"
            checked={onlyChanges}
            onChange={(e) => setOnlyChanges(e.target.checked)}
          />
          只看待改
        </label>

        <span className="h-4 w-px bg-border" />

        <label className="flex items-center gap-1 text-muted-foreground">
          停多久
          <select
            value={pauseMin}
            onChange={(e) => {
              const v = e.target.value
              if (v === "custom") {
                const m = minutes()
                if (m !== null) setPauseMin(String(m))
                return
              }
              setPauseMin(v)
            }}
            className="h-6 rounded-sm border border-input bg-background px-1 text-[11px] outline-none"
            title="到点自动恢复；「一直停」要你手动点恢复"
          >
            <option value="1">1 分钟</option>
            <option value="3">3 分钟</option>
            <option value="5">5 分钟</option>
            <option value="0">一直停</option>
            <option value="custom">自定义…</option>
            {!["0", "1", "3", "5", "custom"].includes(pauseMin) && (
              <option value={pauseMin}>{pauseMin} 分钟</option>
            )}
          </select>
        </label>
        <Button
          size="sm"
          variant="outline"
          className="h-6 px-2 text-[11px]"
          disabled={locked || chosen.size === 0}
          onClick={() => void sell([...picked])}
          title="把这些模型在平台上关掉（不派单），到点或市场回升后自动恢复"
        >
          停售选中 {chosen.size || ""}
        </Button>
        <Button
          size="sm"
          variant="outline"
          className="h-6 px-2 text-[11px]"
          disabled={locked || chosen.size === 0}
          onClick={() => void run(async () => {
            await props.onSetSell([...picked], true)
            setPicked(new Set())
          })}
        >
          恢复选中
        </Button>
        <Button
          size="sm"
          variant="outline"
          className="h-6 px-2 text-[11px] text-destructive hover:text-destructive"
          disabled={locked || rows.length === 0}
          onClick={() => void sell([])}
          title="现在在卖的模型全部停售（按上面的时长）"
        >
          <Power className="h-3 w-3" />
          全部停售
        </Button>
        <Button
          size="sm"
          variant="outline"
          className="h-6 px-2 text-[11px]"
          disabled={locked || pausedCount === 0}
          onClick={() => void run(() => props.onSetSell([], true))}
        >
          全部恢复 {pausedCount || ""}
        </Button>

        <span className="h-4 w-px bg-border" />

        <label className="flex items-center gap-1 text-muted-foreground">
          上限
          <input
            value={capValue}
            onChange={(e) => setCapValue(e.target.value)}
            inputMode="decimal"
            className="num h-6 w-14 rounded-sm border border-input bg-background px-1 text-right text-[11px] outline-none focus-visible:border-primary"
            aria-label="最高出价（折扣上限）"
          />
          <Button
            size="sm"
            variant="outline"
            className="h-6 px-2 text-[11px]"
            disabled={working || chosen.size === 0 || !Number.isFinite(Number(capValue))}
            onClick={() => void run(() => props.onSetCaps([...picked], Number(capValue)))}
            title="给选中的模型单独设最高折扣（不让它跌到更低）"
          >
            设为选中
          </Button>
          <Button
            size="sm"
            variant="ghost"
            className="h-6 px-1.5 text-[11px]"
            disabled={working || capCount === 0}
            onClick={() => void run(() => props.onClearCaps([]))}
            title={`清掉全部 ${capCount} 个独立上限，回落到全局值`}
          >
            清除 {capCount || ""}
          </Button>
        </label>

        {cappedRows.length > 0 && (
          <Button
            size="sm"
            variant="ghost"
            className="h-6 px-1.5 text-[11px] text-warning"
            disabled={working}
            onClick={() => void run(() => props.onSetCaps(cappedRows.map((r) => r.model), 99.9))}
            title="这些模型想动价但被自己的上限挡住了"
          >
            卡上限的 {cappedRows.length} 个 → 放到 99.9%
          </Button>
        )}
        {haltCount > 0 && (
          <Button
            size="sm"
            variant="ghost"
            className="h-6 px-1.5 text-[11px] text-destructive"
            disabled={working}
            onClick={() => void run(() => props.onClearHalt([]))}
            title="把所有模型的停手都解掉，下一轮立刻恢复改价"
          >
            解除停手 {haltCount}
          </Button>
        )}

        <span className="ml-auto flex items-center gap-2 text-muted-foreground">
          {snap?.partial && <span className="brass">更新中 {rows.length} 个</span>}
          {sellJob?.state === "running" && (
            <span className="flex items-center gap-1 brass">
              <Loader2 className="h-3 w-3 animate-spin" />
              停售 {sellJob.done}/{sellJob.total}
            </span>
          )}
          {snap?.ts ? <span className="num">更新于 {new Date(snap.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false })}</span> : null}
        </span>
      </div>

      {/* 表体 */}
      <div className="min-h-0 flex-1 overflow-auto">
        <table className="w-full border-separate border-spacing-0 text-left">
          <thead className="sticky top-0 z-20">
            <tr className="desk-head text-[10px] font-normal text-muted-foreground">
              <th className="w-7 px-2 py-1.5">
                <input
                  type="checkbox"
                  className="h-3 w-3 accent-[hsl(var(--primary))]"
                  checked={allPicked}
                  onChange={() => setPicked(allPicked ? new Set() : new Set(rows.map((r) => r.model)))}
                  aria-label="全选"
                />
              </th>
              <th className="sticky left-0 z-20 desk-head px-2 py-1.5 font-normal">模型</th>
              <th className="w-[92px] px-2 py-1.5 text-right font-normal">我的折扣</th>
              <th className="w-[116px] px-2 py-1.5 font-normal">价尺（贵 → 便宜）</th>
              <th className="w-[86px] px-2 py-1.5 text-right font-normal">主力价</th>
              <th className="w-[74px] px-2 py-1.5 text-right font-normal">最低</th>
              <th className="w-[86px] px-2 py-1.5 text-right font-normal">我 / 对手</th>
              <th className="px-2 py-1.5 font-normal">决策</th>
              <th className="w-[104px] px-2 py-1.5 text-right font-normal">动作</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const isOff = r.modelEnabled === false
              const isSel = selected === r.model
              const upper = modelCaps[r.model]
              return (
                <tr
                  key={r.model}
                  onClick={() => props.onSelect(r)}
                  className={cn(
                    "group cursor-pointer border-b border-border/70 text-[12px] hover:bg-accent/50",
                    isSel && "desk-row-selected"
                  )}
                >
                  <td className="px-2 py-[6px]" onClick={(e) => e.stopPropagation()}>
                    <input
                      type="checkbox"
                      className="h-3 w-3 accent-[hsl(var(--primary))]"
                      checked={chosen.has(r.model)}
                      onChange={() => toggle(r.model)}
                      aria-label={`选择 ${r.model}`}
                    />
                  </td>

                  {/* 模型（粘左） */}
                  <td className="sticky left-0 z-10 bg-background px-2 py-[6px] group-hover:bg-accent/50">
                    <div className="flex items-center gap-1.5">
                      <span className="max-w-[190px] truncate font-medium">{r.model}</span>
                      {isOff && (
                        <span className="rounded-sm border border-destructive/50 bg-destructive/[0.12] px-1 text-[9px] text-destructive">停售</span>
                      )}
                      {upper !== undefined && (
                        <span className="num text-[9px] text-muted-foreground" title="这个模型单独设了最高折扣">
                          ≤{upper}%
                        </span>
                      )}
                      {r.trial && (
                        <span className="num text-[9px] text-warning" title={`正在验证：${r.trial}`}>试次</span>
                      )}
                    </div>
                  </td>

                  {/* 我的折扣 */}
                  <td className="px-2 py-[6px]">
                    {isOff ? (
                      <PauseCell r={r} now={now} busy={locked} onResume={() => void run(() => props.onSetSell([r.model], true))} />
                    ) : (
                      <>
                        <Num strong tone={r.written ? "brass" : undefined}>
                          {fmtPct(r.myPctOff)}
                        </Num>
                        <span className="num block text-right text-[10px] text-muted-foreground">
                          ${fmtPrice(r.myPrice)}
                        </span>
                      </>
                    )}
                  </td>

                  {/* 价尺 */}
                  <td className="px-2 py-[6px]">
                    <PriceRuler
                      my={r.myPctOff}
                      ref={r.refPctOff}
                      floor={r.floorPctOff}
                      paused={isOff}
                    />
                  </td>

                  {/* 主力价 */}
                  <td className="px-2 py-[6px]">
                    <Num>{fmtPct(r.refPctOff)}</Num>
                    <span className="num block text-right text-[10px] text-muted-foreground">
                      {r.refUnits || 0} 家
                    </span>
                  </td>

                  {/* 最低价 */}
                  <td className="px-2 py-[6px]">
                    <Num>{fmtPct(r.floorPctOff)}</Num>
                    <span className="num block text-right text-[10px] text-muted-foreground">
                      {r.rivalUnits ?? 0} 家
                    </span>
                  </td>

                  {/* 供给 */}
                  <td className="px-2 py-[6px]">
                    <span className="num block text-right">
                      <span className="brass">{r.myUnits ?? "—"}</span>
                      <span className="text-muted-foreground"> / {r.rivalUnits ?? "—"}</span>
                    </span>
                    <span className="num block text-right text-[10px] text-muted-foreground">
                      {r.capacityFull ? "产能吃满" : r.util !== null ? `产能 ${Math.round(r.util * 100)}%` : r.myUnitsSource}
                    </span>
                  </td>

                  {/* 决策 */}
                  <td className="max-w-[340px] px-2 py-[6px]">
                    <div className="flex items-center gap-1.5">
                      <KindTag kind={r.reasonKind} deltaPp={r.deltaPp} />
                      <span className="truncate text-[11px] text-muted-foreground" title={`${r.reasonText}\n${r.note || ""}`}>
                        {r.reasonText}
                      </span>
                    </div>
                  </td>

                  {/* 动作 */}
                  <td className="px-2 py-[6px]" onClick={(e) => e.stopPropagation()}>
                    <div className="flex items-center justify-end gap-1">
                      {r.deltaPp !== null && r.deltaPp !== 0 && (
                        <span className={cn("num text-[10px]", r.deltaPp > 0 ? "text-down" : "text-up")}>
                          {r.deltaPp > 0 ? "−" : "+"}
                          {Math.abs(r.deltaPp).toFixed(1)}pp
                        </span>
                      )}
                      <button
                        type="button"
                        onClick={() => props.onOpenPrice(r)}
                        className="rounded-sm border border-border px-1.5 py-px text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary"
                        title="手动改这个模型的折扣，或设它的最高折扣"
                      >
                        改价
                      </button>
                    </div>
                  </td>
                </tr>
              )
            })}
            {rows.length === 0 && (
              <tr>
                <td colSpan={9} className="px-3 py-10 text-center text-[12px] text-muted-foreground">
                  {snap ? "没有匹配的模型" : dryRun ? "还没有跑过一轮：点右上角「跑一轮」" : "还没有数据"}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {/* 页脚：本轮账目 */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-border px-3 py-1 text-[10px] text-muted-foreground">
        <span>检查 <b className="num text-foreground">{sum?.examined ?? 0}</b></span>
        <span>改价 <b className="num text-foreground">{sum?.changed ?? 0}</b></span>
        <span>调用 <b className="num text-foreground">{sum?.calls ?? 0}</b></span>
        <span>耗时 <b className="num text-foreground">{sum?.duration ?? 0}s</b></span>
        <span>不动 <b className="num text-foreground">{sum?.holds ?? 0}</b></span>
        {(sum?.mismatch ?? 0) > 0 && (
          <span className="text-destructive">回读不一致 <b className="num">{sum?.mismatch}</b></span>
        )}
        <span className="ml-auto">
          折扣越大越便宜 · 我 95.2% 对手 95.1% = 我比他便宜 0.1pp
        </span>
      </div>
    </section>
  )
}
