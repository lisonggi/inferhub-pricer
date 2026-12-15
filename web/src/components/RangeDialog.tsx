/**
 * 改价对话框：手动把某个模型的折扣挪到指定位置，顺便管这个模型的折扣范围。
 *
 * 平台唯一的旋钮是 pctOff（越大越便宜，0.1 一格）。所以这里全程用折扣表达，
 * 挂单价只是换算出来的辅助信息。
 *
 * 这里的折扣范围读的是**这一行**实际生效的 min/max（引擎用的是同一份），
 * 所以和决策台工具条里设的范围永远一致，不会出现两套数。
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
import type { ManualValidity, Row } from "@/types"

interface Props {
  row: Row | null
  dryRun: boolean
  /** 平台价格网格（来自 /api/schema 的 grid）；兜底值必须与 price.py 一致 */
  grid?: { min: number; max: number; tick: number }
  /** 这个模型当前生效的最高折扣（行里没有时兜底） */
  maxPctOff?: number
  /** 这个模型当前生效的最低折扣（行里没有时兜底） */
  minPctOff?: number
  /** 没单独设过时用的默认值 */
  globalMax?: number
  globalMin?: number
  onClose: () => void
  onSubmit: (pctOff: number, validity: ManualValidity) => Promise<void>
  /** 保存这个模型的折扣范围（最低 ~ 最高） */
  onSaveRange: (model: string, low: number, high: number) => Promise<void>
  /** 清掉这个模型单独设的范围，回落到默认 */
  onClearRange: (model: string) => Promise<void>
}

export function RangeDialog(props: Props) {
  const { row, dryRun, maxPctOff, minPctOff, globalMax, globalMin,
    grid = { min: 50, max: 99.9, tick: 0.1 } } = props
  // 每次打开（App 用 key 换行）都从当前价重新开始 —— 不需要 effect 同步
  const [pct, setPct] = useState(() => row?.targetPctOff ?? row?.myPctOff ?? Math.min(grid.max, 90))
  // 手动价的有效期（手动 > 范围 > 策略：手动价按这里自己结束）
  const [mode, setMode] = useState<ManualValidity["mode"]>("countdown")
  const [minutes, setMinutes] = useState("15")
  const [untilLocal, setUntilLocal] = useState(() => {
    const d = new Date(Date.now() + 60 * 60 * 1000)
    const pad = (n: number) => String(n).padStart(2, "0")
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
  })
  // 范围以**这一行**实际生效的两个数为准（和决策台、引擎同一份数据）
  const rangeLow = row?.minPctOff ?? minPctOff ?? globalMin ?? grid.min
  const rangeHigh = row?.maxPctOff ?? maxPctOff ?? globalMax ?? grid.max
  const rangeCustom = row?.minPctOffSource === "model" || row?.maxPctOffSource === "model"
  const [lo, setLo] = useState(() => String(rangeLow))
  const [hi, setHi] = useState(() => String(rangeHigh))
  const [busy, setBusy] = useState(false)
  // 打开那一刻的数据年龄（固定下来就够：这个框只活几十秒）
  const [openedAt] = useState(() => Date.now() / 1000)

  if (!row) return null

  const money = priceOf(row.official, pct)
  const lead = row.refPctOff !== null ? pct - row.refPctOff : null
  const hardStop = pct > rangeHigh + 1e-9
  const underLimit = pct < rangeLow - 1e-9
  const overGrid = pct > grid.max + 1e-9 || pct < grid.min - 1e-9
  const inverted = Number(lo) > Number(hi)
  const badLow = !Number.isFinite(Number(lo)) || Number(lo) < grid.min - 1e-9 || Number(lo) > grid.max + 1e-9
  const badHigh = !Number.isFinite(Number(hi)) || Number(hi) < grid.min - 1e-9 || Number(hi) > grid.max + 1e-9
  const staleData = row.dataAt !== null && row.dataAt !== undefined && openedAt - row.dataAt > 90

  const untilTs = untilLocal ? Math.floor(new Date(untilLocal).getTime() / 1000) : 0
  const badMinutes = mode === "countdown" && !(Number(minutes) > 0)
  const badUntil = mode === "until" && !(untilTs > Math.floor(Date.now() / 1000))
  const submit = async () => {
    if (badMinutes || badUntil) return
    const validity: ManualValidity =
      mode === "permanent"
        ? { mode }
        : mode === "until"
          ? { mode, until: untilTs }
          : { mode, minutes: Number(minutes) }
    setBusy(true)
    try {
      await props.onSubmit(Number(pct.toFixed(1)), validity)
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
                ? "还没有市场主力档可比"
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
                  ? `比这个模型的最低折扣 ${rangeLow}% 还贵（更贵那一端）`
                  : `超过这个模型的最高折扣 ${rangeHigh}%（不许跌得更低）`}
            </p>
          )}

          {(hardStop || overGrid || underLimit) && (
            <p className="mt-1 text-[11px] text-muted-foreground">
              手动价优先级最高：范围只会约束「策略」算出来的价，不会拦住你亲手按的价。
            </p>
          )}
        </div>

        {/* 手动价的有效期：倒计时 / 到点 / 永久 */}
        <div className="rounded-sm border border-border p-3">
          <div className="text-[11px]">
            有效期
            <span className="ml-1 text-muted-foreground">
              手动价到期前覆盖一切（含折扣范围）；永久只能点「解锁」结束
            </span>
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            {(
              [
                ["countdown", "倒计时"],
                ["until", "到某个时间"],
                ["permanent", "永久"],
              ] as const
            ).map(([key, label]) => (
              <label
                key={key}
                className="flex cursor-pointer items-center gap-1 text-[11px] text-muted-foreground"
              >
                <input
                  type="radio"
                  name="manual-validity"
                  className="h-3 w-3 accent-[hsl(var(--primary))]"
                  checked={mode === key}
                  onChange={() => setMode(key)}
                />
                {label}
              </label>
            ))}
          </div>
          {mode === "countdown" && (
            <div className="mt-2 flex items-center gap-1.5 text-[11px]">
              <input
                type="number"
                min={1}
                step={1}
                value={minutes}
                onChange={(e) => setMinutes(e.target.value)}
                className="num h-7 w-20 rounded-sm border border-input bg-background px-1.5 text-right text-[12px] focus-visible:border-primary"
                aria-label="倒计时分钟数"
                aria-invalid={badMinutes}
              />
              <span className="text-muted-foreground">分钟</span>
              {badMinutes && <span className="text-warning">必须大于 0</span>}
            </div>
          )}
          {mode === "until" && (
            <div className="mt-2 flex items-center gap-1.5 text-[11px]">
              <input
                type="datetime-local"
                value={untilLocal}
                onChange={(e) => setUntilLocal(e.target.value)}
                className="num h-7 rounded-sm border border-input bg-background px-1.5 text-[12px] focus-visible:border-primary"
                aria-label="有效期到什么时候"
                aria-invalid={badUntil}
              />
              {badUntil && <span className="text-warning">必须晚于现在</span>}
            </div>
          )}
        </div>

        {/* 这个模型的折扣范围（最低 ~ 最高）—— 和决策台是同一份设置 */}
        <div className="rounded-sm border border-border p-2.5">
          <div className="text-[11px]">
            折扣范围
            <span className="ml-1 text-muted-foreground">
              {rangeCustom
                ? "单模型"
                : `默认 ${globalMin ?? grid.min} ~ ${globalMax ?? grid.max}`}
            </span>
          </div>
          <div className="mt-1.5 flex items-center gap-1.5">
            <label className="flex items-center gap-1 text-[10px] text-muted-foreground">
              最低
              <input
                type="number"
                min={grid.min}
                max={grid.max}
                step={grid.tick}
                value={lo}
                onChange={(e) => setLo(e.target.value)}
                className="num h-7 w-20 rounded-sm border border-input bg-background px-1.5 text-right text-[12px] focus-visible:border-primary"
                aria-label="这个模型的最低折扣（最贵那一端）"
                aria-invalid={badLow || inverted}
              />
            </label>
            <label className="flex items-center gap-1 text-[10px] text-muted-foreground">
              最高
              <input
                type="number"
                min={grid.min}
                max={grid.max}
                step={grid.tick}
                value={hi}
                onChange={(e) => setHi(e.target.value)}
                className="num h-7 w-20 rounded-sm border border-input bg-background px-1.5 text-right text-[12px] focus-visible:border-primary"
                aria-label="这个模型的最高折扣（最便宜那一端）"
                aria-invalid={badHigh || inverted}
              />
            </label>
            <Button
              size="sm"
              variant="outline"
              className="h-7 px-2 text-[11px]"
              disabled={busy || inverted || badLow || badHigh}
              onClick={async () => {
                setBusy(true)
                try {
                  await props.onSaveRange(row.model, Number(lo), Number(hi))
                } finally {
                  setBusy(false)
                }
              }}
            >
              保存范围
            </Button>
            {rangeCustom && (
              <Button
                size="sm"
                variant="ghost"
                className="h-7 px-2 text-[11px]"
                disabled={busy}
                onClick={async () => {
                  setBusy(true)
                  try {
                    await props.onClearRange(row.model)
                  } finally {
                    setBusy(false)
                  }
                }}
              >
                清掉，回落默认
              </Button>
            )}
          </div>
          {(inverted || badLow || badHigh) && (
            <p className="mt-1 text-[11px] text-warning">
              {inverted
                ? "最低折扣不能高于最高折扣"
                : `两个数都要在平台范围（${grid.min}–${grid.max}）里`}
            </p>
          )}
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
          <Button
            size="sm"
            onClick={() => void submit()}
            disabled={busy || overGrid || badMinutes || badUntil}
            className="min-w-24"
          >
            {dryRun ? "演练（不下发）" : "确认下发"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
