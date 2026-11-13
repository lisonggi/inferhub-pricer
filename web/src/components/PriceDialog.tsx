import { useEffect, useState } from "react"
import { TriangleAlert } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Slider } from "@/components/ui/slider"
import { Switch } from "@/components/ui/switch"
import { fmtPct, fmtPrice, pctOffOf, priceOf } from "@/lib/utils"
import type { Row } from "@/types"

interface Props {
  row: Row | null
  dryRun: boolean
  onClose: () => void
  onSubmit: (pctOff: number, force: boolean) => Promise<void>
  /** 这个模型当前生效的最高出价（全局值或单模型覆盖后的结果） */
  maxPctOff?: number
  /** 保存这个模型的最高出价（写进 config.model_max_pct_off） */
  onSaveMax?: (model: string, value: number) => Promise<void>
  /** 清除这个模型的独立上限（回落全局值） */
  onClearMax?: (model: string) => Promise<void>
  /** 当前上限是单模型设的还是全局值 */
  maxSource?: "model" | "global"
  /** 全局上限（清除后回落到的值） */
  globalMax?: number
  /** 平台接受的 pctOff 网格（来自 /api/schema，不许在这里硬编码） */
  grid?: { min: number; max: number; tick: number }
}

export function PriceDialog({
  row,
  dryRun,
  onClose,
  onSubmit,
  maxPctOff,
  onSaveMax,
  onClearMax,
  maxSource,
  globalMax,
  grid = { min: 50, max: 99.9, tick: 0.1 },
}: Props) {
  const [pct, setPct] = useState(90)
  const [force, setForce] = useState(false)
  const [saving, setSaving] = useState(false)
  const [cap, setCap] = useState(98)

  useEffect(() => {
    if (row) {
      setPct(row.targetPctOff ?? row.myPctOff ?? 90)
      setForce(false)
      setCap(maxPctOff ?? 98)
    }
  }, [row, maxPctOff])

  if (!row) return null
  const price = priceOf(row.official, pct) ?? 0
  const floorPct = row.floorPctOff ?? pctOffOf(row.floor, row.official)
  const gap = floorPct !== null ? pct - floorPct : null

  return (
    <Dialog open={!!row} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-w-xl">
        <DialogHeader>
          <DialogTitle className="font-mono text-base">{row.model}</DialogTitle>
          <DialogDescription>
            平台只接受 <b>pctOff</b>（折扣百分比，越大越便宜，{grid.tick} 步进，{grid.min}–{grid.max}），同时作用于 input / output。
            对手 95.1%、你 95.2% 就是「你比他便宜 0.1pp」。
          </DialogDescription>
        </DialogHeader>

        <div className="grid grid-cols-3 gap-2 rounded-lg border bg-muted/40 p-3 text-xs">
          <div>
            <div className="text-muted-foreground">对手最低折扣</div>
            <div className="tabular text-sm font-semibold">{fmtPct(floorPct)}</div>
            <div className="tabular text-[10px] text-muted-foreground">
              ${fmtPrice(row.floor)} · 对手 {row.rivalUnits ?? "—"} 家
            </div>
          </div>
          <div>
            <div className="text-muted-foreground">我的折扣</div>
            <div className="tabular text-sm font-semibold">{fmtPct(row.myPctOff)}</div>
            <div className="tabular text-[10px] text-muted-foreground">
              ${fmtPrice(row.myPrice)} · 我的有效供给 {row.myUnits ?? "—"} 个
            </div>
          </div>
          <div>
            <div className="text-muted-foreground">次低 / 总卖家</div>
            <div className="tabular text-sm font-semibold">{fmtPct(row.secondPctOff)}</div>
            <div className="tabular text-[10px] text-muted-foreground">
              次低 ${fmtPrice(row.second)} · 共 {row.supply ?? "—"} 家
            </div>
          </div>
        </div>

        <div className="space-y-3">
          <div className="flex items-center justify-between">
            <Label>折扣百分比 pctOff</Label>
            <div className="flex items-center gap-2">
              <Input
                type="number"
                min={grid.min}
                max={grid.max}
                step={0.1}
                value={pct}
                onChange={(e) =>
                    setPct(
                      Math.max(grid.min, Math.min(grid.max, Number(e.target.value) || grid.min))
                    )
                  }
                className="tabular h-8 w-24 text-right"
              />
              <span className="text-xs text-muted-foreground">%</span>
            </div>
          </div>
          <Slider
                value={[pct]}
                min={grid.min}
                max={grid.max}
                step={grid.tick}
                onValueChange={(v) => setPct(v[0])}
              />
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <Badge variant="secondary">成交价 ≈ ${fmtPrice(price)}</Badge>
            {gap !== null && (
              <Badge variant={Math.abs(gap) < 0.05 ? "outline" : gap > 0 ? "success" : "warning"}>
                {Math.abs(gap) < 0.05 ? "与对手同价" : `${gap > 0 ? "便宜" : "贵"} ${Math.abs(gap).toFixed(1)}pp`}
              </Badge>
            )}
            {row.targetPctOff !== null && (
              <button
                className="rounded-md border px-2 py-0.5 text-[11px] hover:bg-accent"
                onClick={() => setPct(row.targetPctOff as number)}
              >
                用建议值 {fmtPct(row.targetPctOff)}
              </button>
            )}
          </div>
          {price < row.official * 0.01 && (
            <div className="flex items-start gap-2 rounded-md border border-warning/40 bg-warning/10 p-2 text-[11px] text-warning">
              <TriangleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              该价格已低于官方价的 1%，请确认不是手滑。
            </div>
          )}
        </div>

        {onSaveMax && (
          <label className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-muted/40 p-3 text-xs">
            <span className="min-w-[200px] flex-1">
              这个模型的<b>最高出价</b>（折扣上限）
              <span className="block text-[11px] text-muted-foreground">
                当前生效：
                <b className={maxSource === "model" ? "text-primary" : ""}>
                  {maxPctOff == null ? "—" : `${maxPctOff}%`}
                </b>
                （{maxSource === "model" ? "单模型单独设的" : `全局值 ${globalMax ?? "—"}%`}）。
                有的模型本来就该打到 {grid.max}，全局一刀切会把它卡死卖不出去
              </span>
            </span>
            <input
              type="number"
              min={grid.min}
              max={grid.max}
              step={grid.tick}
              value={cap}
              onChange={(e) => setCap(Number(e.target.value))}
              className="tabular w-24 rounded-md border bg-background px-2 py-1 text-right text-xs"
            />
            <Button
              size="sm"
              variant="outline"
              disabled={saving}
              onClick={async () => {
                setSaving(true)
                try {
                  await onSaveMax(row.model, Number(cap.toFixed(1)))
                } finally {
                  setSaving(false)
                }
              }}
            >
              保存上限
            </Button>
            {maxSource === "model" && onClearMax && (
              <Button
                size="sm"
                variant="ghost"
                disabled={saving}
                title={`清除独立上限，回落到全局 ${globalMax ?? "—"}%`}
                onClick={async () => {
                  setSaving(true)
                  try {
                    await onClearMax(row.model)
                  } finally {
                    setSaving(false)
                  }
                }}
              >
                清除
              </Button>
            )}
          </label>
        )}

        {dryRun && (
          <label className="flex items-center justify-between rounded-lg border bg-muted/40 p-3 text-xs">
            <span>
              当前处于 <b>DRY-RUN</b>，手动改价默认不会真正下发。勾选则强制下发。
            </span>
            <Switch checked={force} onCheckedChange={setForce} />
          </label>
        )}

        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={saving}>取消</Button>
          <Button
            variant={dryRun && !force ? "secondary" : "default"}
            disabled={saving}
            onClick={async () => {
              setSaving(true)
              try {
                await onSubmit(Number(pct.toFixed(1)), force)
                onClose()
              } finally {
                setSaving(false)
              }
            }}
          >
            {dryRun && !force ? "模拟下发" : "立即下发"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
