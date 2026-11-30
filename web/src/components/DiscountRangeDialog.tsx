/**
 * 折扣范围：最低折扣（最贵那一端）~ 最高折扣（最便宜那一端）。
 *
 * 只有这一处能设范围（参数面板里那两个全局值已经隐藏）。选中几个模型就设几个，
 * 一个都没选 = 全部。也可以按"每个模型自己的当前折扣 ± 浮动"一键铺开。
 */
import { useState } from "react"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"

interface Props {
  open: boolean
  /** 要设置的模型（空 = 全部） */
  models: string[]
  /** 每个模型当前生效的范围 */
  rangeOf: (model: string) => { min: number | null; max: number | null }
  /** 每个模型当前的折扣（按当前价浮动用） */
  currentOf: (model: string) => number | null
  grid: { min: number; max: number; tick: number }
  onApply: (models: string[], p: { min: number | null; max: number | null }) => Promise<void>
  onBand: (models: string[], delta: number) => Promise<void>
  onClear: (models: string[]) => Promise<void>
  onClose: () => void
}

export function DiscountRangeDialog(props: Props) {
  const { open, models, rangeOf, currentOf, grid } = props
  const first = models[0]
  const seed = first ? rangeOf(first) : { min: null, max: null }
  const [lo, setLo] = useState<string>(seed.min === null ? "" : String(seed.min))
  const [hi, setHi] = useState<string>(seed.max === null ? "" : String(seed.max))
  const [band, setBand] = useState("2")
  const [busy, setBusy] = useState(false)

  const num = (v: string) => (v.trim() === "" ? null : Number(v))
  const badLo = lo !== "" && !Number.isFinite(Number(lo))
  const badHi = hi !== "" && !Number.isFinite(Number(hi))
  const inverted = num(lo) !== null && num(hi) !== null && Number(lo) > Number(hi)
  const missing = models.filter((m) => currentOf(m) === null)
  const scope = models.length ? `${models.length} 个选中` : "全部"

  const run = async (fn: () => Promise<void>) => {
    setBusy(true)
    try {
      await fn()
      props.onClose()
    } finally {
      setBusy(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={(o) => !o && props.onClose()}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle className="text-[13px] font-semibold">折扣范围</DialogTitle>
          <DialogDescription className="text-[11px]">
            {scope} · 数值越大越便宜，{grid.tick} 一格（{grid.min}–{grid.max}）
          </DialogDescription>
        </DialogHeader>

        <div className="grid grid-cols-2 gap-3">
          <label className="flex flex-col gap-1">
            <span className="text-[10px] text-muted-foreground">最低折扣（最贵）</span>
            <input
              value={lo}
              onChange={(e) => setLo(e.target.value)}
              inputMode="decimal"
              placeholder="默认"
              aria-invalid={badLo || inverted}
              className="num h-7 w-full rounded-sm border border-input bg-background px-1.5 text-right text-[12px] focus-visible:border-primary"
            />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-[10px] text-muted-foreground">最高折扣（最便宜）</span>
            <input
              value={hi}
              onChange={(e) => setHi(e.target.value)}
              inputMode="decimal"
              placeholder="默认"
              aria-invalid={badHi || inverted}
              className="num h-7 w-full rounded-sm border border-input bg-background px-1.5 text-right text-[12px] focus-visible:border-primary"
            />
          </label>
        </div>

        {inverted && (
          <p className="text-[11px] text-warning">最低折扣不能高于最高折扣</p>
        )}

        <div className="flex items-center gap-2 border-t border-border pt-3">
          <span className="text-[10px] text-muted-foreground">按各自当前价 ±</span>
          <input
            value={band}
            onChange={(e) => setBand(e.target.value)}
            inputMode="decimal"
            className="num h-7 w-14 rounded-sm border border-input bg-background px-1.5 text-right text-[12px] focus-visible:border-primary"
            aria-label="浮动"
          />
          <Button
            size="sm"
            variant="outline"
            className="h-7 px-2 text-[11px]"
            disabled={busy || !Number.isFinite(Number(band)) || missing.length > 0}
            title={missing.length ? "有模型还没挂价，没法按当前价浮动" : "每个模型各自以现在的折扣为基准上下浮动"}
            onClick={() => void run(() => props.onBand(models, Math.abs(Number(band))))}
          >
            一键铺开
          </Button>
        </div>

        <DialogFooter className="mt-2 gap-2">
          <Button
            size="sm"
            variant="ghost"
            className="h-7 px-2 text-[11px]"
            disabled={busy}
            onClick={() => void run(() => props.onClear(models))}
          >
            清除
          </Button>
          <Button
            size="sm"
            className="h-7 px-3 text-[11px]"
            disabled={busy || inverted || (lo === "" && hi === "") ||
              (lo !== "" && !Number.isFinite(Number(lo))) ||
              (hi !== "" && !Number.isFinite(Number(hi)))}
            onClick={() => void run(() => props.onApply(models, { min: num(lo), max: num(hi) }))}
          >
            应用
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
