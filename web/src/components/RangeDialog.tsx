/**
 * 改价对话框：手动把某个模型的折扣挪到指定位置，或给它单独设一个最高折扣。
 *
 * 平台唯一的旋钮是 pctOff（越大越便宜，0.1 一格）。所以这里全程用折扣表达，
 * 挂单价只是换算出来的辅助信息。
 */
import { useState } from "react"
import { TriangleAlert } from "lucide-react"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { fmtPct, fmtPrice, priceOf, timeAgo } from "@/lib/utils"
import type { Row } from "@/types"

interface Props {
  row: Row | null
  dryRun: boolean
  /** 平台价格网格（来自 /api/schema 的 grid）；兜底值必须与 price.py 一致 */
  grid?: { min: number; max: number; tick: number }
  /** 这个模型当前生效的最高折扣 */
  maxPctOff?: number
  maxSource?: "model" | "global"
  globalMax?: number
  /** 折扣范围贵的那一端（最低折扣，全局值） */
  globalMin?: number
  onClose: () => void
  onSubmit: (pctOff: number, force: boolean) => Promise<void>
  onSaveMax: (model: string, value: number) => Promise<void>
  onClearMax: (model: string) => Promise<void>
}

export function RangeDialog(props: Props) {
  const { row, dryRun, maxPctOff, maxSource, globalMax, globalMin,
    grid = { min: 50, max: 99.9, tick: 0.1 } } = props
  // 每次打开（App 用 key 换行）都从当前价重新开始 —— 不需要 effect 同步
  const [pct, setPct] = useState(() => row?.targetPctOff ?? row?.myPctOff ?? Math.min(grid.max, 90))
  const [force, setForce] = useState(false)
  const [cap, setCap] = useState(() => maxPctOff ?? Number(globalMax ?? 98))
  const [busy, setBusy] = useState(false)
  // 打开那一刻的数据年龄（固定下来就够：这个框只活几十秒）
  const [openedAt] = useState(() => Date.now() / 1000)

  if (!row) return null

  const money = priceOf(row.official, pct)
  const lead = row.refPctOff !== null ? pct - row.refPctOff : null
  const hardStop = maxPctOff !== undefined && pct > maxPctOff + 1e-9
  const underLimit = globalMin !== undefined && pct < globalMin - 1e-9
  const overGrid = pct > grid.max + 1e-9 || pct < grid.min - 1e-9
  const staleData = row.dataAt !== null && row.dataAt !== undefined && openedAt - row.dataAt > 90

  const submit = async () => {
    setBusy(true)
    try {
      await props.onSubmit(Number(pct.toFixed(1)), force)
    } finally {
      setBusy(false)
    }
  }

  return (
    <Dialog open={!!row} onOpenChange={(o) => !o && props.onClose()}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle className="num text-[13px] font-semibold">{row.model}</DialogTitle>
          <DialogDescription className="text-[11px]">
            平台只接受折扣（pctOff）：{grid.tick} 一格，{grid.min}–{grid.max}。数值越大越便宜，
            同时作用于 input / output 两个价格。
          </DialogDescription>
        </DialogHeader>

        {/* 目标价 */}
        <div className="rounded-sm border border-border bg-card p-3">
          <div className="flex items-end justify-between">
            <div>
              <div className="text-[10px] text-muted-foreground">现在</div>
              <div className="num text-[15px]">{fmtPct(row.myPctOff)}</div>
              <div className="num text-[10px] text-muted-foreground">${fmtPrice(row.myPrice)}</div>
            </div>
            <div className="pb-2 text-muted-foreground">→</div>
            <div className="text-right">
              <div className="text-[10px] text-muted-foreground">改成</div>
              <div className="num text-[26px] font-semibold leading-none brass">{pct.toFixed(1)}%</div>
              <div className="num text-[10px] text-muted-foreground">${fmtPrice(money)}</div>
            </div>
          </div>

          <input
            type="range"
            min={grid.min}
            max={grid.max}
            step={grid.tick}
            value={pct}
            onChange={(e) => setPct(Number(e.target.value))}
            className="mt-3 w-full accent-[hsl(var(--primary))]"
            aria-label="选择折扣"
          />

          <div className="mt-2 flex items-center gap-2">
            <input
              type="number"
              min={grid.min}
              max={grid.max}
              step={grid.tick}
              value={pct}
              onChange={(e) => setPct(Number(e.target.value))}
              className="num h-7 w-24 rounded-sm border border-input bg-background px-1.5 text-right text-[12px] focus-visible:border-primary"
              aria-label="折扣数值"
              aria-invalid={overGrid}
            />
            <span className="text-[11px] text-muted-foreground">
              {lead === null
                ? "还没有市场主力价可比"
                : lead > 0
                  ? `比主力便宜 ${lead.toFixed(1)}pp`
                  : lead < 0
                    ? `比主力贵 ${Math.abs(lead).toFixed(1)}pp`
                    : "和主力同价"}
            </span>
          </div>

          {(hardStop || overGrid || underLimit) && (
            <p role="alert" className="mt-2 flex items-start gap-1.5 text-[11px] text-warning">
              <TriangleAlert aria-hidden="true" className="mt-[1px] h-3 w-3 shrink-0" />
              {overGrid
                ? `超出平台接受范围（${grid.min}–${grid.max}）`
                : underLimit
                  ? `低于你设的最低折扣 ${globalMin}%`
                  : `超过这个模型的最高折扣 ${maxPctOff}%（${maxSource === "model" ? "单模型单独设的" : "全局值"}）`}
            </p>
          )}

          {(hardStop || overGrid || underLimit) && (
            <label className="mt-1 flex cursor-pointer items-center gap-1.5 text-[11px] text-muted-foreground">
              <input
                type="checkbox"
                className="h-3 w-3 accent-[hsl(var(--destructive))]"
                checked={force}
                onChange={(e) => setForce(e.target.checked)}
              />
              我确认要越过护栏，强制下发
            </label>
          )}
        </div>

        {/* 这个模型的最高折扣 */}
        <div className="rounded-sm border border-border p-2.5">
          <div className="flex items-center justify-between text-[11px]">
            <span>
              最高折扣（不许跌得更低）
              <span className="ml-1 text-muted-foreground">
                当前 {maxPctOff ?? "—"}%{maxSource === "model" ? " · 单模型" : ` · 全局 ${globalMax ?? "—"}%`}
              </span>
            </span>
          </div>
          <div className="mt-1.5 flex items-center gap-1.5">
            <input
              type="number"
              min={grid.min}
              max={grid.max}
              step={grid.tick}
              value={cap}
              onChange={(e) => setCap(Number(e.target.value))}
              className="num h-7 w-24 rounded-sm border border-input bg-background px-1.5 text-right text-[12px] focus-visible:border-primary"
              aria-label="这个模型的最高折扣"
            />
            <Button
              size="sm"
              variant="outline"
              className="h-7 px-2 text-[11px]"
              disabled={busy || !Number.isFinite(cap)}
              onClick={async () => {
                setBusy(true)
                try {
                  await props.onSaveMax(row.model, Number(cap.toFixed(1)))
                } finally {
                  setBusy(false)
                }
              }}
            >
              只保存最高折扣
            </Button>
            {maxSource === "model" && (
              <Button
                size="sm"
                variant="ghost"
                className="h-7 px-2 text-[11px]"
                disabled={busy}
                onClick={async () => {
                  setBusy(true)
                  try {
                    await props.onClearMax(row.model)
                  } finally {
                    setBusy(false)
                  }
                }}
              >
                清掉，回落全局
              </Button>
            )}
          </div>
        </div>

        {staleData && (
          <p className="text-[11px] text-warning">
            数据读于 {timeAgo(openedAt - (row.dataAt ?? openedAt))}，市场可能已经变了 ——
            先点状态条上的「刷新」重算一遍，再来改价更稳。
          </p>
        )}

        <DialogFooter>
          <Button variant="ghost" size="sm" onClick={props.onClose} disabled={busy}>
            取消
          </Button>
          <Button size="sm" onClick={() => void submit()} disabled={busy || overGrid} className="min-w-24">
            {dryRun ? "演练（不下发）" : "确认下发"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
