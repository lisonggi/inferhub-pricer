import { useEffect, useRef } from "react"
import { Eraser, Terminal } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import type { LogLine } from "@/types"
import { reasonLabel } from "@/lib/api"
import { fmtPrice, pctOffOf } from "@/lib/utils"

const LEVEL_STYLE: Record<string, string> = {
  info: "text-muted-foreground",
  warn: "text-warning",
  error: "text-destructive",
  decision: "text-foreground",
}

const pct = (v: unknown, digits = 1) =>
  v === null || v === undefined || Number.isNaN(Number(v)) ? "—" : `${Number(v).toFixed(digits)}%`

function lineText(l: LogLine): string {
  if (l.level === "decision") {
    const r = l as Record<string, unknown>
    const official = Number(r.official ?? 0)
    const floorPct = pctOffOf(r.floor === null || r.floor === undefined ? null : Number(r.floor), official)
    const bits = [
      String(r.model),
      String(r.reasonText || reasonLabel(String(r.reason ?? ""))),
      `${pct(r.my_pct_off)} → ${pct(r.target_pct_off)}`,
      `对手 ${pct(floorPct)}`,
    ]
    if (r.floor_units !== null && r.floor_units !== undefined) bits.push(`对手供给 ${r.floor_units}`)
    if (r.my_units !== null && r.my_units !== undefined) bits.push(`我的供给 ${r.my_units}`)
    if (r.supply !== null && r.supply !== undefined) bits.push(`总供给 ${r.supply}`)
    if (r.floor !== null && r.floor !== undefined) {
      bits.push(`价 $${fmtPrice(Number(r.floor))} → $${fmtPrice(Number(r.target_price ?? 0))}`)
    }
    if (r.note) bits.push(String(r.note))
    return bits.join(" · ")
  }
  return (l.msg as string) || JSON.stringify(l)
}

export function LogPanel({ logs, onClear }: { logs: LogLine[]; onClear: () => void }) {
  const boxRef = useRef<HTMLDivElement>(null)
  const stick = useRef(true)

  useEffect(() => {
    const el = boxRef.current
    if (el && stick.current) el.scrollTop = el.scrollHeight
  }, [logs])

  return (
    <Card className="flex min-h-[240px] flex-col">
      <CardHeader className="flex-row items-center justify-between space-y-0 pb-2">
        <div>
          <CardTitle className="text-sm">运行日志</CardTitle>
          <CardDescription className="text-xs">SSE 实时推送，每行一个决策/事件（折扣为主）</CardDescription>
        </div>
        <div className="flex items-center gap-2">
          <Badge variant="secondary" className="tabular">{logs.length} 行</Badge>
          <Button size="sm" variant="ghost" className="h-7 px-2" onClick={onClear}>
            <Eraser className="h-3.5 w-3.5" />
            清屏
          </Button>
        </div>
      </CardHeader>
      <CardContent className="p-0">
        <div
          ref={boxRef}
          onScroll={(e) => {
            const el = e.currentTarget
            stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40
          }}
          className="h-[220px] overflow-y-auto rounded-b-xl bg-muted/40 px-3 py-2 font-mono text-[11px] leading-relaxed dark:bg-black/40"
        >
          {logs.length === 0 && (
            <div className="flex items-center gap-2 text-muted-foreground">
              <Terminal className="h-3.5 w-3.5" /> 等待事件…
            </div>
          )}
          {logs.map((l) => (
            <div key={l.seq} className="flex gap-2 whitespace-pre-wrap break-all">
              <span className="shrink-0 text-muted-foreground/60">
                {new Date(l.ts).toLocaleTimeString("zh-CN", { hour12: false })}
              </span>
              <span className={LEVEL_STYLE[l.level] || ""}>{lineText(l)}</span>
            </div>
          ))}
        </div>
      </CardContent>
    </Card>
  )
}
