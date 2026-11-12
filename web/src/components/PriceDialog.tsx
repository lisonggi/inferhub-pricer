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
}

export function PriceDialog({ row, dryRun, onClose, onSubmit }: Props) {
  const [pct, setPct] = useState(90)
  const [force, setForce] = useState(false)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (row) {
      setPct(row.targetPctOff ?? row.myPctOff ?? 90)
      setForce(false)
    }
  }, [row])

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
            平台只接受 <b>pctOff</b>（折扣百分比，越大越便宜，0.1 步进，50–99.9），同时作用于 input / output。
            对手 95.1%、你 95.2% 就是「你比他便宜 0.1pp」。
          </DialogDescription>
        </DialogHeader>

        <div className="grid grid-cols-3 gap-2 rounded-lg border bg-muted/40 p-3 text-xs">
          <div>
            <div className="text-muted-foreground">对手最低折扣</div>
            <div className="tabular text-sm font-semibold">{fmtPct(floorPct)}</div>
            <div className="tabular text-[10px] text-muted-foreground">
              ${fmtPrice(row.floor)} · 对手 {row.floorUnits ?? "—"} 家
            </div>
          </div>
          <div>
            <div className="text-muted-foreground">我的折扣</div>
            <div className="tabular text-sm font-semibold">{fmtPct(row.myPctOff)}</div>
            <div className="tabular text-[10px] text-muted-foreground">
              ${fmtPrice(row.myPrice)} · 我的供给 {row.myUnits ?? "—"} 个账号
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
                min={50}
                max={99.9}
                step={0.1}
                value={pct}
                onChange={(e) => setPct(Math.max(50, Math.min(99.9, Number(e.target.value) || 50)))}
                className="tabular h-8 w-24 text-right"
              />
              <span className="text-xs text-muted-foreground">%</span>
            </div>
          </div>
          <Slider value={[pct]} min={50} max={99.9} step={0.1} onValueChange={(v) => setPct(v[0])} />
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
