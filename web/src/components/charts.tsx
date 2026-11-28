/**
 * 分析面板的图表基元 —— 手写 SVG，不引图表库。
 *
 * 三张图回答三件不同的事：
 *   DailyEarnings  最近 30 天的收入走势（整体需求有没有变）
 *   GapVolume      每个模型「我比主力贵多少」×「卖了多少」（贵的到底卖不卖得掉）
 *   GapBar         表格里的价差小条（扫一眼就知道谁贵）
 *
 * 约定：坐标轴只标首/中/尾，数据点用 <title> 做原生悬浮提示；颜色只借设计系统的
 * 语义色（success / destructive / warning / primary），不新造色。
 */
import { useEffect, useRef, useState, type RefObject } from "react"

import { cn, fmtFixed, fmtTokens } from "@/lib/utils"
import type { AnalysisModelRow } from "@/types"

/** 容器的真实像素宽度（SVG 不用 viewBox 拉伸，文字才不会被拽变形）。 */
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

/** 金额的紧凑写法（轴标签用）：大额不带小数，小额留两位。 */
function money(v: number): string {
  if (!Number.isFinite(v)) return "—"
  if (Math.abs(v) >= 100) return `$${v.toFixed(0)}`
  if (Math.abs(v) >= 10) return `$${v.toFixed(1)}`
  return `$${v.toFixed(2)}`
}

/** 笔数：一万以下原样，以上缩写（轴标签不要挤成一团）。 */
function count(v: number): string {
  return v >= 10_000 ? fmtTokens(v) : String(Math.round(v))
}

function ChartEmpty({ text }: { text: string }) {
  return (
    <div className="flex h-full min-h-[96px] items-center justify-center px-3 text-[11px] text-muted-foreground">
      {text}
    </div>
  )
}

const AXIS = "hsl(var(--muted-foreground))"
const GRID = "hsl(var(--border))"
const BRASS = "hsl(var(--primary))"
const UP = "hsl(var(--success))"
const DOWN = "hsl(var(--destructive))"

// ---------------------------------------------------------------------------
// 日收入
// ---------------------------------------------------------------------------
export function DailyEarnings({ data }: { data: { d: string; amount: number }[] }) {
  const [ref, measured] = useWidth<HTMLDivElement>()
  const width = Math.max(260, measured || 420)
  const height = 148
  const padL = 42
  const padR = 10
  const padT = 12
  const padB = 18
  const innerW = width - padL - padR
  const innerH = height - padT - padB
  const max = Math.max(0, ...data.map((p) => p.amount))
  const top = max > 0 ? max : 1
  const slot = innerW / Math.max(1, data.length)
  const barW = Math.max(2, Math.min(16, slot - 2))
  const y = (v: number) => padT + innerH * (1 - v / top)

  // 7 日均线：窗口不足 7 天就有几天算几天
  const ma = data.map((_, i) => {
    const slice = data.slice(Math.max(0, i - 6), i + 1)
    return slice.reduce((s, p) => s + p.amount, 0) / slice.length
  })
  const line = ma
    .map((v, i) => `${i === 0 ? "M" : "L"}${(padL + slot * (i + 0.5)).toFixed(1)},${y(v).toFixed(1)}`)
    .join(" ")
  const ticks = [0, top / 2, top]
  const last = data.length - 1
  const labelAt = [0, Math.floor(last / 3), Math.floor((last * 2) / 3), last]

  return (
    <div ref={ref} className="w-full">
      {data.length === 0 ? (
        <ChartEmpty text="还没有日收入数据" />
      ) : (
        <svg width={width} height={height} role="img" aria-label="最近 30 天日收入">
          {ticks.map((t) => (
            <g key={t}>
              <line x1={padL} x2={width - padR} y1={y(t)} y2={y(t)} stroke={GRID} strokeWidth={1} />
              <text x={padL - 5} y={y(t) + 3} textAnchor="end" fontSize={10} fill={AXIS} className="num">
                {money(t)}
              </text>
            </g>
          ))}
          {data.map((p, i) => {
            const bh = innerH * (p.amount / top)
            return (
              <rect
                key={p.d}
                x={padL + slot * i + (slot - barW) / 2}
                y={padT + innerH - bh}
                width={barW}
                height={Math.max(0, bh)}
                fill={i === last ? BRASS : "hsl(var(--primary) / 0.5)"}
              >
                <title>{`${p.d} · $${fmtFixed(p.amount, 2)}`}</title>
              </rect>
            )
          })}
          <path d={line} fill="none" stroke={BRASS} strokeWidth={1.5} strokeLinejoin="round">
            <title>7 日均线</title>
          </path>
          {labelAt.map((i) => {
            const cx = padL + slot * (i + 0.5)
            return (
              <text
                key={data[i].d}
                x={Math.max(padL + 14, Math.min(width - padR - 14, cx))}
                y={height - 5}
                textAnchor="middle"
                fontSize={10}
                fill={AXIS}
                className="num"
              >
                {data[i].d.slice(5)}
              </text>
            )
          })}
        </svg>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// 价差 × 成交
// ---------------------------------------------------------------------------
const TONE: Record<AnalysisModelRow["verdict"], string> = {
  selling: UP,
  no_demand: AXIS,
  too_expensive: DOWN,
  borderline: "hsl(var(--warning))",
  not_listed: GRID,
  paused: GRID,
  unknown: GRID,
}

export function GapVolume({
  rows,
  selected,
  onPick,
}: {
  rows: AnalysisModelRow[]
  selected: string | null
  onPick: (model: string) => void
}) {
  const [ref, measured] = useWidth<HTMLDivElement>()
  const width = Math.max(260, measured || 420)
  const height = 148
  const padL = 42
  const padR = 12
  const padT = 16
  const padB = 20
  const innerW = width - padL - padR
  const innerH = height - padT - padB

  const points = rows.filter((r) => r.gapPp !== null && r.reqs !== null)
  const priced = points.length
  if (priced === 0) {
    return (
      <div ref={ref}>
        <ChartEmpty text="没有挂单价 —— 跑一轮之后这里才有价差" />
      </div>
    )
  }

  // x：价差（pp）。域按数据自适应（不居中），否则 +22pp 这种离群点会画到画布外
  const gaps = points.map((p) => p.gapPp as number)
  const lo = Math.min(-1, Math.floor(Math.min(...gaps)))
  const hi = Math.max(1, Math.ceil(Math.max(...gaps)))
  const span = hi - lo || 2
  const x = (gap: number) => padL + innerW * ((gap - lo) / span)
  const zero = x(0)

  const maxReqs = Math.max(1, ...points.map((p) => p.reqs as number))
  const maxEarn = Math.max(1e-9, ...points.map((p) => p.earnings))
  const y = (reqs: number) => padT + innerH * (1 - Math.sqrt(Math.max(0, reqs) / maxReqs))
  // 面积 ∝ 收入（半径按平方根缩），再给一个可见下限
  const radius = (earn: number) => Math.max(2.5, 10 * Math.sqrt(Math.max(0, earn) / maxEarn))

  const yTicks = [0, maxReqs / 2, maxReqs]
  // 没成交的点落在基线上：按出现顺序抬高几像素，别叠成一排黑点
  const flatOrder = points.filter((p) => p.reqs === 0).map((p) => p.model)
  const placed = points.map((p) => {
    const real = p.gapPp as number
    const r = radius(p.earnings)
    const lift = p.reqs === 0 ? 5 + (flatOrder.indexOf(p.model) % 3) * 3 : 0
    const cx = Math.max(padL + r, Math.min(padL + innerW - r, x(real)))
    const cy = Math.max(padT + r, Math.min(padT + innerH - lift, y(p.reqs as number) - lift))
    return { p, real, r, cx, cy, flat: p.reqs === 0 }
  })
  // 只给收入最高的 3 个点标名字（再多就糊了）
  const labeled = new Set(
    [...placed].sort((a, b) => b.p.earnings - a.p.earnings).slice(0, 3).map((d) => d.p.model)
  )

  return (
    <div ref={ref} className="w-full">
      <svg width={width} height={height} role="img" aria-label="价差与成交">
        <rect x={padL} y={padT} width={zero - padL} height={innerH} fill="hsl(var(--destructive) / 0.07)" />
        <rect x={zero} y={padT} width={padL + innerW - zero} height={innerH} fill="hsl(var(--success) / 0.09)" />
        <text x={padL + 3} y={padT + 10} fontSize={10} fill={DOWN}>
          我更贵
        </text>
        <text x={padL + innerW - 3} y={padT + 10} fontSize={10} fill={UP} textAnchor="end">
          我不比主力贵
        </text>
        {yTicks.map((t) => (
          <g key={t}>
            <line x1={padL} x2={padL + innerW} y1={y(t)} y2={y(t)} stroke={GRID} strokeWidth={1} />
            <text x={padL - 5} y={y(t) + 3} textAnchor="end" fontSize={10} fill={AXIS} className="num">
              {count(t)}
            </text>
          </g>
        ))}
        <line x1={zero} x2={zero} y1={padT} y2={padT + innerH} stroke={GRID} strokeDasharray="3 3" />
        {[lo, 0, hi].map((g) => (
          <text
            key={g}
            x={x(g)}
            y={height - 6}
            textAnchor={g === lo ? "start" : g === hi ? "end" : "middle"}
            fontSize={10}
            fill={AXIS}
            className="num"
          >
            {g > 0 ? `+${g}` : g}pp
          </text>
        ))}
        {placed.map(({ p, real, r, cx, cy, flat }) => {
          const active = p.model === selected
          return (
            <g key={p.model} onClick={() => onPick(p.model)} className="cursor-pointer">
              <circle
                cx={cx}
                cy={cy}
                r={r}
                fill={flat ? "none" : TONE[p.verdict]}
                fillOpacity={active ? 0.95 : 0.6}
                stroke={flat ? TONE[p.verdict] : active ? "hsl(var(--foreground))" : "none"}
                strokeWidth={flat || active ? 1.2 : 0}
              >
                <title>
                  {`${p.model}\n成交 ${p.reqs ?? 0} 笔 · 收入 $${fmtFixed(p.earnings, 2)}\n价差 ${real > 0 ? "+" : ""}${real.toFixed(1)}pp（正 = 我更便宜）`}
                </title>
              </circle>
              {labeled.has(p.model) && (() => {
                const name = (p.model.split("/").pop() ?? "").slice(0, 16)
                const right = cx + r + 3
                const flip = right + name.length * 6 > width - padR
                return (
                  <text
                    x={flip ? cx - r - 3 : right}
                    y={cy + 3}
                    textAnchor={flip ? "end" : "start"}
                    fontSize={10}
                    fill={AXIS}
                    className="num"
                  >
                    {name}
                  </text>
                )
              })()}
            </g>
          )
        })}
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
          fill={positive ? UP : DOWN}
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
