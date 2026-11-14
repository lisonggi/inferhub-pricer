/**
 * 顶部状态条：一眼看完「现在是什么状态、下一轮什么时候、要不要手动干预」。
 *
 * 左侧是身份与模式（LIVE / 演练），中间是本轮计数，右侧是动作。
 * 只有 LIVE 用黄铜色，演练模式是灰的 —— 免得把"在真花钱"看漏。
 */
import { useEffect, useState } from "react"
import { CircleDot, Loader2, Moon, Play, RefreshCw, Sun, Wallet } from "lucide-react"

import { Button } from "@/components/ui/button"
import { cn, timeAgo } from "@/lib/utils"
import { resolveTheme, type Theme } from "@/lib/theme"
import type { Snapshot, Status } from "@/types"

export type View = "desk" | "book" | "settings"

interface Props {
  status: Status | null
  snap: Snapshot | null
  busy: boolean
  theme: Theme
  view: View
  onView: (v: View) => void
  onRun: () => void
  onToggleAuto: (v: boolean) => void
  onMode: (live: boolean) => void
  onTheme: (t: Theme) => void
  onAccounts: () => void
  onCalibrate: () => void
  /** 真的去市场读一遍，同时把我自己的挂单 / 账号 / 余额 / 收入重新拉一遍（不写价） */
  onRefresh: () => void
  /** 正在校准（量价）：期间先别跑一轮 */
  calibrating?: boolean
  /** 当前档位（shy / steady / fast / push / clear） */
  strategy?: string
  /** 档位选项（来自 /api/schema，别在前端再抄一份词） */
  strategies?: { value: string; label: string }[]
  onStrategy?: (v: string) => void
  /** 快照时间（秒级时间戳） */
  lastUpdate: number | null
  /** 每秒走一次的当前时间（用来显示"快照多旧"） */
  nowAt: number
}

function pad(n: number) {
  return n < 10 ? `0${n}` : String(n)
}

function Countdown({ at }: { at: number | null | undefined }) {
  const [now, setNow] = useState(() => Date.now() / 1000)
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now() / 1000), 1000)
    return () => clearInterval(t)
  }, [])
  if (!at) return <span className="text-muted-foreground">—</span>
  const left = Math.max(0, Math.round(at - now))
  return (
    <span className="num">
      {pad(Math.floor(left / 60))}:{pad(left % 60)}
    </span>
  )
}

/** "快照 12 秒前" —— 数据新不新，一眼就有答案。 */
function ageText(ts: number, nowMs: number): string {
  return timeAgo(nowMs / 1000 - ts)
}

function Counter({
  label,
  value,
  tone,
  title,
}: {
  label: string
  value: number | string
  tone?: "up" | "down" | "brass" | "plain"
  title?: string
}) {
  return (
    <span className="flex items-baseline gap-1" title={title}>
      <span className="text-[10px] uppercase tracking-wide text-muted-foreground">{label}</span>
      <span
        className={cn(
          "num text-[13px] font-semibold",
          tone === "up" && "text-up",
          tone === "down" && "text-down",
          tone === "brass" && "brass",
          tone === "plain" && "text-foreground"
        )}
      >
        {value}
      </span>
    </span>
  )
}

export function StatusRail(props: Props) {
  const { status, snap, busy, theme, view, onView } = props
  const live = !!status && status.dryRun === false
  const running = busy || !!status?.running || status?.job === "running"
  const sum = snap?.summary ?? status?.lastSummary ?? null
  const rows = snap?.rows ?? []
  const paused = rows.filter((r) => r.modelEnabled === false).length
  const halted = rows.filter((r) => r.halted).length
  const dumping = rows.filter((r) => r.dumping).length
  // 号池一个可接单的账号都没有：这一轮引擎只算不改价（额度问题，不是价格问题）
  const noQuota = rows.length > 0 && rows.every((r) => (r.routable ?? 0) === 0)
  const capped = rows.filter((r) => r.capped).length
  const darkNow = resolveTheme(theme) === "dark"

  return (
    <header className="sticky top-0 z-30 border-b border-border bg-background/95 backdrop-blur">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 px-3 py-2 lg:flex-nowrap">
        {/* 身份 */}
        <div className="flex items-baseline gap-2">
          <h1 className="text-[15px] font-semibold tracking-tight">出价台</h1>
          <span className="num text-[10px] text-muted-foreground">
            {status?.version ?? "—"}
            {typeof status?.rev === "number" ? ` · rev ${status.rev}` : ""}
          </span>
        </div>

        {/* 模式：LIVE 才是黄铜 */}
        <button
          type="button"
          onClick={() => props.onMode(!live)}
          title={live ? "当前是实盘：点一下回到演练模式" : "当前是演练：点一下切到实盘（会真实改价）"}
          className={cn(
            "flex items-center gap-1.5 rounded-sm border px-2 py-[3px] text-[11px] font-medium",
            live
              ? "border-primary/60 bg-primary/10 brass"
              : "border-border bg-muted text-muted-foreground hover:text-foreground"
          )}
        >
          <CircleDot
            aria-hidden="true"
            className={cn("h-3 w-3", running && live && "animate-[pulse-dot_1.4s_ease-in-out_infinite]")}
          />
          {live ? "实盘" : "演练"}
        </button>

        {/* 卖法（档位）：决定挂价落在市场主力价的哪一格 */}
        {props.strategies && props.strategies.length > 0 && (
          <div
            className="flex items-center gap-0.5 rounded-sm border border-border p-0.5"
            role="radiogroup"
            aria-label="卖法（档位）"
          >
            {props.strategies.map((s) => {
              const name = s.label.split(" —— ")[0]
              const on = (props.strategy ?? "steady") === s.value
              return (
                <button
                  key={s.value}
                  type="button"
                  role="radio"
                  aria-checked={on}
                  onClick={() => props.onStrategy?.(s.value)}
                  title={s.label}
                  className={cn(
                    "px-1.5 py-[2px] text-[11px] transition-colors",
                    on ? "bg-primary/15 text-primary brass" : "text-muted-foreground hover:text-foreground"
                  )}
                >
                  {name}
                </button>
              )
            })}
          </div>
        )}

        {/* 自动 + 倒计时 */}
        <div className="flex items-center gap-2 text-[11px]">
          <label className="flex cursor-pointer items-center gap-1.5 text-muted-foreground">
            <input
              type="checkbox"
              className="h-3 w-3 accent-[hsl(var(--primary))]"
              checked={!!status?.autoRun}
              onChange={(e) => props.onToggleAuto(e.target.checked)}
              aria-label="自动跑（按间隔自动跑一轮）"
              title={
                live ? "勾上 = 按间隔自动跑一轮（真实改价）" : "演练模式下「自动跑」= 按间隔自动刷新（算决策、不下发）"
              }
            />
            自动跑
          </label>
          <span className="text-muted-foreground">下一轮</span>
          <Countdown at={status?.nextRunAt} />
          {typeof props.lastUpdate === "number" && (
            <span className="num text-[10px] text-muted-foreground" title="这份快照是什么时候算出来的">
              · 快照 {ageText(props.lastUpdate, props.nowAt)}
            </span>
          )}
        </div>

        {/* 本轮计数 */}
        <div
          className="flex flex-wrap items-center gap-x-3 gap-y-1 border-l border-border pl-3 text-[11px]"
          aria-live="polite"
          aria-atomic="true"
        >
          <Counter label="模型" value={rows.length || "—"} />
          <Counter label="待改" value={sum?.would_change ?? 0} tone={(sum?.would_change ?? 0) ? "brass" : "plain"} />
          <Counter label="已改" value={sum?.changed ?? 0} tone="plain" />
          <Counter
            label="回读"
            value={sum?.verified ?? 0}
            tone={(sum?.mismatch ?? 0) > 0 ? "down" : "up"}
            title={`回读校验通过 ${sum?.verified ?? 0} 个${sum?.mismatch ? `，不一致 ${sum.mismatch} 个` : ""}`}
          />
          {halted > 0 && (
            <Counter
              label="熔断"
              value={halted}
              tone="down"
              title="系统自己熔断了（连续同向改价触发，默认 30 分钟）：可以手动解除，或等它自己到点"
            />
          )}
          {dumping > 0 && (
            <Counter
              label="防砸价"
              value={dumping}
              tone="down"
              title="有人挂出离谱低价（低于恶意砸价线），这些模型我不跟 —— 不是熔断，下一轮会自己重判"
            />
          )}
          {capped > 0 && <Counter label="封顶" value={capped} tone="plain" title="折扣已经到自己的最高折扣，不能再更便宜" />}
          {paused > 0 && <Counter label="停售" value={paused} tone="plain" />}
          {noQuota && (
            <span
              className="text-destructive"
              title="平台现在没有可接单的账号（额度抽干 / 冷却 / 待复查）。这一轮引擎只算不改价 —— 额度一回来，下一轮自己就把价改上去"
            >
              号池可接单 0 · 只诊断不下发
            </span>
          )}
          {!!status?.failStreak && (
            <span className="text-destructive" title="连续失败轮数">连败 {status.failStreak}</span>
          )}
          {status?.probe?.state === "running" && (
            <span
              className="flex items-center gap-1 brass"
              title="长时间没卖出去（或判定没号）的格子，正在自动校准「我挂出了几家」：临时抬到没人出价的价位，量完自动还原"
            >
              <Loader2 aria-hidden="true" className="h-3 w-3 animate-spin" />
              校准 {status.probe.model?.split("/").slice(-1)[0] ?? ""}
            </span>
          )}
          {status?.sell?.state === "running" && (
            <span className="flex items-center gap-1 brass">
              <Loader2 className="h-3 w-3 animate-spin" />
              停售 {status.sell.done}/{status.sell.total}
            </span>
          )}
        </div>

        {/* 动作 */}
        <div className="ml-auto flex items-center gap-1.5">
          <nav className="mr-1 hidden items-center gap-0.5 rounded-sm border border-border p-0.5 sm:flex" aria-label="视图">
            {(
              [
                ["desk", "挂单与决策"],
                ["book", "全市场"],
                ["settings", "参数"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                aria-current={view === key}
                onClick={() => onView(key)}
                className={cn(
                  "px-2 py-1 text-[11px] transition-colors",
                  view === key
                    ? "bg-accent text-accent-foreground"
                    : "text-muted-foreground hover:text-foreground"
                )}
              >
                {label}
              </button>
            ))}
          </nav>

          <Button
            size="sm"
            variant="outline"
            className="h-7 px-2 text-[11px]"
            onClick={props.onRefresh}
            disabled={running || props.calibrating}
            title="真的去市场读一遍（/market + /catalog + 各 upstream 的报价），同时把我的挂单、账号状态、余额与收入重新拉一遍 —— 全程不写任何价格"
          >
            {running ? (
              <Loader2 aria-hidden="true" className="h-3 w-3 animate-spin" />
            ) : (
              <RefreshCw aria-hidden="true" className="h-3 w-3" />
            )}
            刷新
          </Button>
          {/* 演练模式下「跑一轮」只是一次不下发的计算，和「刷新」等价 —— 藏起来，少一个要选的词 */}
          {live && (
            <Button
              size="sm"
              className="h-7 px-2 text-[11px]"
              onClick={props.onRun}
              disabled={running || props.calibrating}
              title="让引擎跑一轮并真实改价（实盘）"
            >
              {running ? (
                <Loader2 aria-hidden="true" className="h-3 w-3 animate-spin" />
              ) : (
                <Play aria-hidden="true" className="h-3 w-3" />
              )}
              跑一轮
            </Button>
          )}
          <Button
            size="sm"
            variant="ghost"
            className="h-7 w-7 p-0"
            onClick={props.onAccounts}
            disabled={!status?.hasKey}
            title="账号管理"
            aria-label="账号管理"
          >
            <Wallet aria-hidden="true" className="h-3.5 w-3.5" />
          </Button>
          <Button
            size="sm"
            variant="ghost"
            className="h-7 px-2 text-[11px]"
            onClick={props.onCalibrate}
            disabled={running || props.calibrating || !status?.hasKey}
            title="量一次「我在每个模型挂出了几家」：临时抬到一个没人出价的价位，量完自动还原"
          >
            {props.calibrating ? (
              <Loader2 aria-hidden="true" className="h-3 w-3 animate-spin" />
            ) : null}
            {props.calibrating ? "校准中" : "校准"}
          </Button>
          <Button
            size="sm"
            variant="ghost"
            className="h-7 w-7 p-0"
            onClick={() => props.onTheme(darkNow ? "light" : "dark")}
            title={darkNow ? "切到浅色" : "切到深色"}
            aria-label="切换深浅色"
          >
            {darkNow ? (
              <Sun aria-hidden="true" className="h-3.5 w-3.5" />
            ) : (
              <Moon aria-hidden="true" className="h-3.5 w-3.5" />
            )}
          </Button>
        </div>
      </div>
    </header>
  )
}
