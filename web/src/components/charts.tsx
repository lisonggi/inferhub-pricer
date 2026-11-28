/**
 * 分析页的图表 —— 手写 SVG，不引图表库。
 *
 * 两张图共用一条时间轴（数据都来自决策日志，见 inferhub_pricer/timeline.py）：
 *   VolumeChart  我的成交笔数（面积）+ 对手家数（右轴线）
 *   PriceChart   我的挂单价 vs 市场最低价
 *
 * 日志只在「结论变化」时写一行，所以这是稀疏采样：线连起来、不补零、不插值；
 * 每个采样点都能悬停看到具体数值。
 */
import { useEffect, useRef, useState, type RefObject } from "react"

import { cn, fmtFixed, fmtPrice, fmtTokens } from "@/lib/utils"
import type { TimelinePoint } from "@/types"

function useWidth<T extends HTMLElement>(): [RefObject<T | null>, number] {
  const ref = useRef<T | null>(null)
  const [width, setWidth] = useState(0)
  useEffect(() => {
    const el = ref.current
    if (!el) return
    const measure = () => setWidth(el.clientWidth)
    measure()
    if (typeof ResizeObserver === "undefined") return
    const ro = new ResizeObserver(measure)
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  return [ref, width]
}

function count(v: number): string {
  return v >= 10_000 ? fmtTokens(v) : String(Math.round(v))
}

function money(v: number): string {
  if (!Number.isFinite(v)) return "—"
  if (Math.abs(v) >= 10) return v.toFixed(2)
  if (Math.abs(v) >= 1) return v.toFixed(3)
  return v.toFixed(4)
}

/** 时间轴：4 个刻度，跨天时带上日期。 */
function timeLabels(t0: number, t1: number): { t: number; label: string }[] {
  const out = []
  const span = t1 - t0
  for (let i = 0; i < 4; i++) {
    const t = t0 + (span * i) / 3
    const d = new Date(t * 1000)
    const hhmm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`
    out.push({
      t,
      label: span > 20 * 3600 ? `${d.getMonth() + 1}/${d.getDate()} ${hhmm}` : hhmm,
    })
  }
  return out
}

const PAD_L = 40
const PAD_R = 42
const PAD_T = 10
const PAD_B = 18

interface Frame {
  width: number
  height: number
  x: (t: number) => number
  y: (v: number) => number
  y2: (v: number) => number
  innerW: number
  innerH: number
  t0: number
  t1: number
  lo: number
  hi: number
  lo2: number
  hi2: number
}

function frame(rows: TimelinePoint[], width: number, height: number,
               pick: (r: TimelinePoint) => number | null | undefined,
               pick2?: (r: TimelinePoint) => number | null | undefined,
               zeroBase = false): Frame | null {
  if (rows.length === 0) return null
  const t0 = rows[0].t
  const t1 = Math.max(rows[rows.length - 1].t, t0 + 60)
  const values = rows.map(pick).filter((v): v is number => typeof v === "number" && Number.isFinite(v))
  const values2 = (pick2 ? rows.map(pick2) : []).filter(
    (v): v is number => typeof v === "number" && Number.isFinite(v)
  )
  const hiRaw = Math.max(1e-9, ...values)
  const loRaw = Math.min(...values)
  const pad = (hiRaw - loRaw) * 0.12 || Math.abs(hiRaw) * 0.08 || 1
  const lo = zeroBase ? 0 : Math.max(0, loRaw - pad)
  const hi = hiRaw + pad
  const hi2 = Math.max(1, ...values2) * 1.15
  const innerW = width - PAD_L - PAD_R
  const innerH = height - PAD_T - PAD_B
  const x = (t: number) => PAD_L + (innerW * (t - t0)) / (t1 - t0)
  const y = (v: number) => PAD_T + innerH * (1 - (v - lo) / (hi - lo || 1))
  const y2 = (v: number) => PAD_T + innerH * (1 - v / (hi2 || 1))
  return { width, height, x, y, y2, innerW, innerH, t0, t1, lo, hi, lo2: 0, hi2 }
}

function path(rows: TimelinePoint[], f: Frame,
              pick: (r: TimelinePoint) => number | null | undefined,
              scale: "y" | "y2" = "y"): string {
  const fn = scale === "y" ? f.y : f.y2
  let d = ""
  let open = false
  for (const r of rows) {
    const v = pick(r)
    if (typeof v !== "number" || !Number.isFinite(v)) {
      open = false
      continue
    }
    const px = f.x(r.t)
    const py = fn(v)
    d += `${open ? "L" : "M"}${px.toFixed(1)},${py.toFixed(1)}`
    open = true
  }
  return d
}

function ChartEmpty({ text }: { text: string }) {
  return (
    <div className="flex h-full min-h-[110px] items-center justify-center px-3 text-[11px] text-muted-foreground">
      {text}
    </div>
  )
}

const GRID = "hsl(var(--border))"
const AXIS = "hsl(var(--muted-foreground))"
const BRASS = "hsl(var(--primary))"
const MUTED = "hsl(var(--muted-foreground) / 0.75)"

function Axis({ f, ticks }: { f: Frame; ticks: { v: number; label: string }[] }) {
  return (
    <>
      {ticks.map((t) => (
        <g key={t.v}>
          <line x1={PAD_L} x2={PAD_L + f.innerW} y1={f.y(t.v)} y2={f.y(t.v)} stroke={GRID} />
          <text x={PAD_L - 5} y={f.y(t.v) + 3} textAnchor="end" fontSize={10} fill={AXIS} className="num">
            {t.label}
          </text>
        </g>
      ))}
    </>
  )
}

function TimeAxis({ f }: { f: Frame }) {
  return (
    <>
      {timeLabels(f.t0, f.t1).map((tick, i) => (
        <text
          key={`${tick.t}-${i}`}
          x={Math.max(PAD_L + 12, Math.min(PAD_L + f.innerW - 12, f.x(tick.t)))}
          y={f.height - 4}
          textAnchor={i === 0 ? "start" : i === 3 ? "end" : "middle"}
          fontSize={10}
          fill={AXIS}
          className="num"
        >
          {tick.label}
        </text>
      ))}
    </>
  )
}

// ---------------------------------------------------------------------------
// 成交 + 对手家数
// ---------------------------------------------------------------------------
export function VolumeChart({ rows }: { rows: TimelinePoint[] }) {
  const [ref, measured] = useWidth<HTMLDivElement>()
  const width = Math.max(280, measured || 480)
  const height = 150
  const f = frame(rows, width, height, (r) => r.n, (r) => r.sellers, true)
  if (!f) {
    return (
      <div ref={ref}>
        <ChartEmpty text="日志里还没有这个模型的成交记录" />
      </div>
    )
  }
  const line = path(rows, f, (r) => r.n)
  const area = `${line}L${f.x(rows[rows.length - 1].t).toFixed(1)},${(PAD_T + f.innerH).toFixed(1)}L${f.x(rows[0].t).toFixed(1)},${(PAD_T + f.innerH).toFixed(1)}Z`
  const sellers = path(rows, f, (r) => r.sellers, "y2")
  const ticks = [f.lo, (f.lo + f.hi) / 2, f.hi].map((v) => ({ v, label: count(v) }))

  return (
    <div ref={ref} className="w-full">
      <svg width={width} height={height} role="img" aria-label="我的成交量与对手家数">
        <Axis f={f} ticks={ticks} />
        <path d={area} fill="hsl(var(--primary) / 0.14)" stroke="none" />
        <path d={line} fill="none" stroke={BRASS} strokeWidth={1.6} strokeLinejoin="round" />
        <path d={sellers} fill="none" stroke={MUTED} strokeWidth={1.2} strokeDasharray="3 3" />
        <text x={PAD_L + f.innerW} y={PAD_T + 8} textAnchor="end" fontSize={10} fill={AXIS}>
          对手轴 0–{count(f.hi2 / 1.15)}
        </text>
        {rows.map((r) => (
          <circle key={r.t} cx={f.x(r.t)} cy={f.y(r.n)} r={2.2} fill={BRASS} fillOpacity={0.9}>
            <title>{`${new Date(r.t * 1000).toLocaleTimeString("zh-CN", { hour12: false })}\n成交 ${r.n} 笔（30 分钟滚动）${r.sellers == null ? "" : ` · 对手 ${r.sellers} 家`}`}</title>
          </circle>
        ))}
        <TimeAxis f={f} />
      </svg>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 我的价 vs 市场最低价
// ---------------------------------------------------------------------------
export function PriceChart({ rows }: { rows: TimelinePoint[] }) {
  const [ref, measured] = useWidth<HTMLDivElement>()
  const width = Math.max(280, measured || 480)
  const height = 150
  const hasPrice = rows.some((r) => r.my != null || r.floor != null)
  const f = hasPrice ? frame(rows, width, height, (r) => r.my ?? r.floor ?? null) : null
  if (!f) {
    return (
      <div ref={ref}>
        <ChartEmpty text="日志里还没有这个模型的价格记录" />
      </div>
    )
  }
  const mine = path(rows, f, (r) => r.my)
  const floor = path(rows, f, (r) => r.floor)
  const ticks = [f.lo, (f.lo + f.hi) / 2, f.hi].map((v) => ({ v, label: money(v) }))

  return (
    <div ref={ref} className="w-full">
      <svg width={width} height={height} role="img" aria-label="我的挂单价与市场最低价">
        <Axis f={f} ticks={ticks} />
        <path d={floor} fill="none" stroke={MUTED} strokeWidth={1.3} strokeDasharray="4 3" />
        <path d={mine} fill="none" stroke={BRASS} strokeWidth={1.7} strokeLinejoin="round" />
        {rows.map((r) => {
          if (r.my == null && r.floor == null) return null
          const gap = r.gapPp
          return (
            <g key={r.t}>
              {r.my != null && (
                <circle cx={f.x(r.t)} cy={f.y(r.my)} r={2.2} fill={BRASS}>
                  <title>{`${new Date(r.t * 1000).toLocaleTimeString("zh-CN", { hour12: false })}\n我的 ${fmtPrice(r.my, 6)} $/Mtok（${r.myPct ?? "—"}%）`}</title>
                </circle>
              )}
              {r.floor != null && (
                <circle cx={f.x(r.t)} cy={f.y(r.floor)} r={2.2} fill={MUTED}>
                  <title>{`${new Date(r.t * 1000).toLocaleTimeString("zh-CN", { hour12: false })}\n市场最低 ${fmtPrice(r.floor, 6)} $/Mtok（${r.floorPct ?? "—"}%）${gap == null ? "" : `\n我比最低价 ${gap >= 0 ? "便宜" : "贵"} ${Math.abs(gap).toFixed(1)}pp`}`}</title>
                </circle>
              )}
            </g>
          )
        })}
        <TimeAxis f={f} />
      </svg>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 表格里的价差小条
// ---------------------------------------------------------------------------
export function GapBar({ gap }: { gap: number | null }) {
  const full = 9
  if (gap === null) return <span className="text-muted-foreground">—</span>
  const capped = Math.max(-full, Math.min(full, gap))
  const w = (Math.abs(capped) / full) * 26
  const positive = capped >= 0
  return (
    <span
      className="inline-flex w-[58px] items-center gap-1"
      title="价差 = 我的折扣 − 主力价（正 = 我比主力便宜）"
    >
      <svg width={30} height={8} aria-hidden="true" className="shrink-0">
        <line x1={15} x2={15} y1={0} y2={8} stroke="hsl(var(--border))" />
        <rect
          x={positive ? 15 : 15 - w}
          y={1.5}
          width={Math.max(1, w)}
          height={5}
          fill={positive ? "hsl(var(--success))" : "hsl(var(--destructive))"}
          opacity={0.75}
        />
      </svg>
      <span className={cn("num text-[11px]", positive ? "text-muted-foreground" : "text-down")}>
        {gap > 0 ? "+" : ""}
        {gap.toFixed(1)}
      </span>
    </span>
  )
}
