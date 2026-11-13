/**
 * 价尺：一行里最要紧的一件事 —— 「我」相对「市场主力」在哪。
 *
 * 横轴是折扣（pctOff，越大越便宜），左贵右便宜。三个刻度：
 *   最低（全市场最便宜的散户价）  主力（跳过零星小档的参照价）  我（我的挂单）
 * 主力的位置画成一根竖线，我和它的差用色带表示：
 *   我在主力右边 = 比主力便宜（让价，红）；左边 = 比主力贵（可以抬，绿）。
 */
import { cn } from "@/lib/utils"

interface Props {
  my: number | null
  ref: number | null
  floor: number | null
  /** paused = 停售中：不显示"我"，只显示行情 */
  paused?: boolean
  /** lg 用在决策台：更高、带数字标签 */
  size?: "sm" | "lg"
  /** 表格里同一行的数字紧挨着它 —— 屏幕阅读器读数字就够了，别重复读标尺 */
  ariaHidden?: boolean
  className?: string
}

const PAD = 0.9            // 两端留一点余量，免得刻度贴边
const MIN_SPAN = 2.4       // 太窄的区间看不清相对位置，强制拉开

function domain(values: number[]): [number, number] {
  if (!values.length) return [90, 100]
  const lo = Math.min(...values)
  const hi = Math.max(...values)
  let a = lo - PAD
  let b = hi + PAD
  if (b - a < MIN_SPAN) {
    const mid = (a + b) / 2
    a = mid - MIN_SPAN / 2
    b = mid + MIN_SPAN / 2
  }
  return [Math.max(50, a), Math.min(100.5, b)]
}

export function PriceRuler({ my, ref, floor, paused, size = "sm", ariaHidden, className }: Props) {
  const values = [my, ref, floor].filter((v): v is number => v !== null && v !== undefined)
  const [lo, hi] = domain(values)
  const span = hi - lo || 1
  const at = (v: number) => `${Math.min(100, Math.max(0, ((v - lo) / span) * 100))}%`
  const lg = size === "lg"

  const mine = paused ? null : my
  const lead = mine !== null && ref !== null ? mine - ref : null   // >0 = 我比主力便宜

  return (
    <div
      className={cn(
        "relative w-full select-none",
        lg ? "h-9" : "h-4",
        className
      )}
      role={ariaHidden ? "presentation" : "img"}
      aria-hidden={ariaHidden || undefined}
      aria-label={ariaHidden ? undefined : (
        `折扣标尺 ${lo.toFixed(1)} 到 ${hi.toFixed(1)}：` +
        `最低 ${floor === null ? "无" : floor.toFixed(1)}、` +
        `主力 ${ref === null ? "无" : ref.toFixed(1)}、` +
        (mine === null ? "我没有挂单" : `我 ${mine.toFixed(1)}`)
      )}
    >
      {/* 基线 */}
      <div
        className={cn(
          "absolute inset-x-0 top-1/2 -translate-y-1/2 bg-border",
          lg ? "h-px" : "h-px"
        )}
      />

      {/* 我 vs 主力的差：让价（红）/ 抬价空间（绿） */}
      {lead !== null && ref !== null && Math.abs(lead) > 0.05 && (
        <div
          className={cn(
            "absolute top-1/2 -translate-y-1/2 rounded-full",
            lg ? "h-1.5" : "h-[3px]",
            lead > 0 ? "bg-destructive/55" : "bg-success/55"
          )}
          style={{
            left: at(Math.min(ref, mine!)),
            width: `calc(${at(Math.max(ref, mine!))} - ${at(Math.min(ref, mine!))})`,
          }}
        />
      )}

      {/* 最低价：一根短竖线（散户/僵尸挂单常在这里） */}
      {floor !== null && (
        <div
          className="absolute top-1/2 h-2.5 w-px -translate-y-1/2 bg-muted-foreground/60"
          style={{ left: at(floor) }}
          title={`全市场最低 ${floor.toFixed(1)}%`}
        />
      )}

      {/* 主力价：全高竖线，市场的锚 */}
      {ref !== null && (
        <>
          <div
            className="absolute inset-y-0 w-px bg-foreground/45"
            style={{ left: at(ref) }}
            title={`市场主力 ${ref.toFixed(1)}%`}
          />
          {lg && (
            <div
              className="absolute -bottom-0.5 -translate-x-1/2 text-[10px] text-muted-foreground"
              style={{ left: at(ref) }}
            >
              主力
            </div>
          )}
        </>
      )}

      {/* 我：黄铜实心点（全站唯一强调色） */}
      {mine !== null && (
        <>
          <div
            className={cn(
              "absolute top-1/2 -translate-x-1/2 -translate-y-1/2 rounded-full bg-primary ring-2 ring-background",
              lg ? "h-3.5 w-3.5" : "h-2.5 w-2.5"
            )}
            style={{ left: at(mine) }}
            title={`我的挂单 ${mine.toFixed(1)}%`}
          />
          {lg && (
            <div
              className="absolute -top-1 -translate-x-1/2 text-[10px] font-semibold text-primary"
              style={{ left: at(mine) }}
            >
              我 {mine.toFixed(1)}
            </div>
          )}
        </>
      )}
    </div>
  )
}
