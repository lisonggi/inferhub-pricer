/**
 * 日志流：贴在底部的等宽流水，默认跟着最新一行走。
 *
 * 决策行只显示后端下发的 reasonText（前端不认得原因码），价格用 折扣 表达 ——
 * 和表格里的口径完全一致。
 */
import { useEffect, useMemo, useRef, useState } from "react"
import { ChevronDown, ChevronUp, Eraser } from "lucide-react"

import { cn, fmtPrice, fmtTime, pctOffOf } from "@/lib/utils"
import type { LogLine } from "@/types"

interface Props {
  logs: LogLine[]
  /** 只看这个平台（"" / 不传 = 全部平台）。只影响表头那一小段说明，过滤在调用方做 */
  scope?: string
  onClear: () => void
}

function num(v: unknown): number | null {
  const n = typeof v === "number" ? v : typeof v === "string" ? Number(v) : NaN
  return Number.isFinite(n) ? n : null
}

function pct(v: unknown): string {
  const n = num(v)
  return n === null ? "—" : `${n.toFixed(1)}%`
}

function lineText(l: LogLine): string {
  if (l.level === "decision") {
    const r = l as Record<string, unknown>
    const official = num(r.official) ?? 0
    const floorPct = pctOffOf(num(r.floor), official)
    const bits = [
      String(r.model ?? ""),
      String(r.reasonText || r.reason || ""),
      `${pct(r.my_pct_off)} → ${pct(r.target_pct_off)}`,
      floorPct === null ? "" : `最低 ${floorPct.toFixed(1)}%`,
    ]
    if (num(r.my_units) !== null) bits.push(`我 ${num(r.my_units)}`)
    if (num(r.floor_units) !== null) bits.push(`对手 ${num(r.floor_units)}`)
    if (num(r.floor) !== null) bits.push(`$${fmtPrice(num(r.floor))}`)
    return bits.filter(Boolean).join("  ")
  }
  return String(l.msg ?? "")
}

export function LogStream({ logs, scope, onClear }: Props) {
  const [open, setOpen] = useState(true)
  const [tall, setTall] = useState(false)
  const [onlyImportant, setOnlyImportant] = useState(false)
  const boxRef = useRef<HTMLDivElement | null>(null)
  const followRef = useRef(true)

  const shown = useMemo(
    () => (onlyImportant ? logs.filter((l) => l.level !== "info") : logs),
    [logs, onlyImportant]
  )

  useEffect(() => {
    const box = boxRef.current
    if (!box || !open || !followRef.current) return
    box.scrollTop = box.scrollHeight
  }, [shown, open])

  return (
    <section className="flex flex-col border-t border-border bg-card">
      <div className="flex items-center gap-2 px-3 py-1 text-[11px]">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          className="flex items-center gap-1 text-muted-foreground hover:text-foreground"
          aria-expanded={open}
        >
          {open ? <ChevronDown className="h-3 w-3" /> : <ChevronUp className="h-3 w-3" />}
          日志流
          <span className="num text-[10px]">({logs.length})</span>
          {scope && (
            <span
              className="rounded-sm border border-border px-1 text-[10px] text-muted-foreground"
              title={`只显示 ${scope} 的日志（启动 / 成交流水 / 限速这类全局行仍然保留）；切到「全部」看所有平台`}
            >
              {scope}
            </span>
          )}
        </button>
        {open && (
          <>
            <label className="flex cursor-pointer items-center gap-1.5 text-muted-foreground">
              <input
                type="checkbox"
                className="h-3 w-3 accent-[hsl(var(--primary))]"
                checked={onlyImportant}
                onChange={(e) => setOnlyImportant(e.target.checked)}
              />
              只看决策与告警
            </label>
            <button
              type="button"
              onClick={() => setTall((v) => !v)}
              className="text-muted-foreground hover:text-foreground"
            >
              {tall ? "矮一点" : "高一点"}
            </button>
            <button
              type="button"
              onClick={onClear}
              className="ml-auto flex items-center gap-1 text-muted-foreground hover:text-foreground"
            >
              <Eraser aria-hidden="true" className="h-3 w-3" />
              清空
            </button>
          </>
        )}
      </div>

      {open && (
        <div
          ref={boxRef}
          role="log"
          aria-live="polite"
          aria-relevant="additions"
          aria-label="运行日志"
          onScroll={(e) => {
            const el = e.currentTarget
            followRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24
          }}
          className={cn("overflow-auto border-t border-border px-2 py-1", tall ? "h-80" : "h-36")}
        >
          {shown.map((l) => (
            <div key={l.seq} className="flex gap-2 py-px text-[11px] leading-tight">
              <span className="num shrink-0 text-muted-foreground">{fmtTime(l.ts)}</span>
              <span
                className={cn(
                  "shrink-0 text-[10px]",
                  l.level === "error"
                    ? "text-destructive"
                    : l.level === "warn"
                      ? "text-warning"
                      : l.level === "decision"
                        ? "brass"
                        : "text-muted-foreground"
                )}
              >
                {l.level === "decision" ? "决策" : l.level === "warn" ? "告警" : l.level === "error" ? "错误" : "信息"}
              </span>
              <span className={cn("min-w-0 break-all", l.level === "error" && "text-destructive")}>
                {lineText(l)}
              </span>
            </div>
          ))}
          {shown.length === 0 && (
            <div className="py-4 text-center text-[11px] text-muted-foreground">
              {scope ? `${scope} 还没有日志（切到「全部」看所有平台）` : "还没有日志"}
            </div>
          )}
        </div>
      )}
    </section>
  )
}
