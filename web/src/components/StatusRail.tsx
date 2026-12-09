/**
 * 顶部状态条：一眼看完「现在是什么状态、下一轮什么时候、要不要手动干预」。
 *
 * 左侧是身份与模式（LIVE / 演练），中间是本轮计数，右侧是动作。
 * 只有 LIVE 用黄铜色，演练模式是灰的 —— 免得把"在真花钱"看漏。
 */
import { useEffect, useRef, useState } from "react"
import { CircleDot, Loader2, Moon, Play, RefreshCw, Sun, Wallet } from "lucide-react"

import { AnimatedNumber } from "@/components/AnimatedNumber"
import { Button } from "@/components/ui/button"
import { cn, fmtFixed, fmtUsd, timeAgo } from "@/lib/utils"
import { useNow } from "@/lib/use-now"
import { resolveTheme, type Theme } from "@/lib/theme"
import type { PlatformInfo, Snapshot, Status } from "@/types"

export type View = "desk" | "book" | "analysis" | "settings"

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
  /** 点钱包 / 收入 / 账号池这几个数：弹出「每个账户」明细（总量 = 各账户之和） */
  onAccountsDetail?: () => void
  /** 真的去市场读一遍，同时把我的挂单 / 余额 / 收入重新拉一遍（不写价） */
  onRefresh: () => void
  /** 只读一遍余额 / 收益 / 我的报价（不跑市场、不改价）：按钮就长在「收入」旁边 */
  onRefreshIncome?: () => void
  incomeBusy?: boolean
  /** 当前档位（shy / steady / fast / push / clear）—— 已经按选中的平台解析过 */
  strategy?: string
  /** 档位选项（来自 /api/schema，别在前端再抄一份词） */
  strategies?: { value: string; label: string }[]
  onStrategy?: (v: string) => void
  /** AI 决策状态（开关就长在卖法旁边：AI 接管时卖法只是备用） */
  ai?: Status["ai"]
  onToggleAi?: (v: boolean) => void
  /** 我能挂单的平台（多平台时才有切换器） */
  platforms?: PlatformInfo[]
  /** 当前只看哪个平台；"" = 全部 */
  platform?: string
  onPlatform?: (slug: string) => void
}

function pad(n: number) {
  return n < 10 ? `0${n}` : String(n)
}

function Countdown({ at, fallback }: { at: number | null | undefined; fallback?: string }) {
  const now = useNow() / 1000
  if (!at) return <span className="text-muted-foreground">{fallback ?? "—"}</span>
  const left = Math.max(0, Math.round(at - now))
  return (
    <span className="num">
      {pad(Math.floor(left / 60))}:{pad(left % 60)}
    </span>
  )
}

/** 实时定价：显示"距上一拍多久"和"从输入变化到写出用了多久"。 */
function LiveClock({ stats, dryRun }: { stats?: Status["realtimeStats"]; dryRun?: boolean }) {
  const now = useNow() / 1000
  const at = stats?.stats?.lastTickAt ?? null
  const age = at ? Math.max(0, now - at) : null
  const ms = stats?.stats?.latencyMs
  const dead = stats && !stats.running
  return (
    <div className="flex items-center gap-2 text-[11px]"
         title={dead ? "实时定价应该开着，但线程没在跑" : "上一拍距今 · 从数据变化到改价发出"}>
      <span className={cn("flex items-center gap-1",
                          dead ? "text-destructive" : dryRun ? "text-muted-foreground" : "text-up")}>
        <span className={cn("h-1.5 w-1.5 rounded-full",
                            dead ? "bg-destructive" : dryRun ? "bg-muted-foreground" : "bg-up animate-pulse")} />
        实时
      </span>
      <span className="num text-muted-foreground">
        {age === null ? "—" : `${age.toFixed(1)}s`}
      </span>
      {typeof ms === "number" && ms > 0 && (
        <span className="num text-muted-foreground">{Math.round(ms)}ms</span>
      )}
    </div>
  )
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

/** 收入速率的单位：秒 / 分 / 时（选择记在 localStorage，刷新后还在）。 */
const INCOME_UNITS = [
  ["s", "秒", 1],
  ["m", "分", 60],
  ["h", "时", 3600],
] as const

type IncomeUnit = (typeof INCOME_UNITS)[number][0]

function useIncomeUnit(): [IncomeUnit, (u: IncomeUnit) => void] {
  const [unit, setUnit] = useState<IncomeUnit>(() => {
    const saved = localStorage.getItem("ih_income_unit")
    return INCOME_UNITS.some(([k]) => k === saved) ? (saved as IncomeUnit) : "s"
  })
  const pick = (u: IncomeUnit) => {
    setUnit(u)
    localStorage.setItem("ih_income_unit", u)
  }
  return [unit, pick]
}

/** 太小/太大的数都按量级选小数位，别出现 "0.00" 或者一长串 0。 */
function fmtRate(value: number): string {
  const dp = value >= 1 ? 2 : value >= 0.01 ? 4 : 6
  return fmtUsd(value, dp)
}

/** 一段时长（秒）-> 「42 秒 / 10 分 0 秒 / 1 小时 5 分」。timeAgo 是"多久以前"，这里不能用。 */
function fmtSpan(seconds: number): string {
  const s = Math.max(0, Math.round(seconds))
  if (s < 60) return `${s} 秒`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m} 分 ${s % 60} 秒`
  const h = Math.floor(m / 60)
  return `${h} 小时 ${m % 60} 分`
}

/**
 * 钱包：收益（平台累计）+ 余额（消费）。合成一个元素而不是两个 Counter ——
 * 状态条本来就挤，两个"标签+数字"要多占一格。
 */
function WalletBadge({ balances, mineAge, onOpen }: {
  balances?: Record<string, string>
  mineAge?: number | null
  /** 点一下看每个账户的余额明细（总量 = 各账户之和） */
  onOpen?: () => void
}) {
  const earn = Number(balances?.publisherEarningsUsdc ?? balances?.publisher_earnings ?? 0)
  const cash = Number(balances?.consumerBalanceUsdc ?? balances?.consumer_balance ?? 0)
  const pending = Number(balances?.payout_pending ?? 0)
  const age = typeof mineAge === "number"
    ? `，${Math.max(0, mineAge).toFixed(0)} 秒前读到`
    : ""
  return (
    <button
      type="button"
      onClick={onOpen}
      disabled={!onOpen}
      className="flex items-baseline gap-1 disabled:cursor-default"
      title={`平台累计收益 $${fmtUsd(earn)}；消费余额 $${fmtUsd(cash)}${
        pending ? `；待结 $${fmtUsd(pending)}` : ""
      }（后台每 6 秒读一次${age}${onOpen ? "；点一下看每个账户" : ""}）`}
    >
      <span className="text-[10px] uppercase tracking-wide text-muted-foreground">钱包</span>
      <AnimatedNumber
        value={earn}
        format={(v) => `$${fmtFixed(v, 6)}`}
        className="num inline-block min-w-[10ch] text-[13px] font-semibold brass"
      />
      <span className="text-[10px] text-muted-foreground">
        / 余 <AnimatedNumber value={cash} format={(v) => fmtFixed(v, 6)} />
      </span>
      {pending > 0 && (
        <span className="text-[10px] text-muted-foreground">· 待结 ${fmtFixed(pending, 6)}</span>
      )}
    </button>
  )
}

/**
 * 收入速率：**最近一段窗口**（后端滑动窗口，默认 5 分钟）里赚了多少 ÷ 时长。
 *
 * 口径来自平台的累计收入（`balances.publisherEarningsUsdc`）差值：窗口每来一次读数
 * （后台 6 秒一次 / 用户点一下「刷新收入」）就重算一遍，6 秒级的抖动被摊平。
 * 单位可切 秒 / 分 / 时；「刷新收入」按钮就在旁边 —— 同类的东西放一起。
 */
function IncomeMeter({ perSecond, usd, span, onRefresh, busy, onOpen }: {
  perSecond?: number | null
  usd?: number | null
  span?: number
  onRefresh?: () => void
  busy?: boolean
  /** 点收入数字看每个账户的收入明细（总量 = 各账户之和） */
  onOpen?: () => void
}) {
  const [unit, pick] = useIncomeUnit()
  const found = INCOME_UNITS.find(([k]) => k === unit) ?? INCOME_UNITS[0]
  const factor = found[2]
  const label = found[1]
  const rate = typeof perSecond === "number" ? perSecond * factor : null
  const since = typeof span === "number" && span >= 60 ? fmtSpan(span) : null
  // 小数位**按显示单位固定**：跟着数值大小变（0.009999 -> 6 位、0.01 -> 4 位）会让
  // 同一行数字在动画中间忽然长短不一，观感就是"抖"。
  const dp = unit === "s" ? 6 : unit === "m" ? 4 : 3
  // 涨红跌绿（中国习惯）**只给收入**用：收益（钱包）不染涨跌色，保持黄铜。
  //
  // 判据就一条：**这一次读数 vs 上一次读数**，大了红、小了绿。
  //   · 更早的版本加过"8 秒内不换色 + 0.5% 死区"，结果真实的小涨被整段吞掉 ——
  //     界面上数字明明涨了却不变红（用户看到的就是这个 bug）；
  //   · 30 秒窗口方向又太钝：平均值缓慢下滑时会连着几分钟都是绿的。
  // 现在的死区只用来挡"显示上根本没变"（小于千分之一 / 小于最低位），此时**保持**原色。
  // 换显示单位（×60 / ×3600）时重置，别拿旧口径比。
  const prevRef = useRef<{ v: number; unit: IncomeUnit } | null>(null)
  const [trend, setTrend] = useState<"rise" | "fall" | "flat">("flat")
  useEffect(() => {
    if (rate === null) return
    const prev = prevRef.current
    if (!prev || prev.unit !== unit) {
      prevRef.current = { v: rate, unit }
      setTrend("flat")
      return
    }
    const eps = Math.max(Math.abs(prev.v) * 1e-4, 1e-9)
    const diff = rate - prev.v
    prevRef.current = { v: rate, unit }
    if (Math.abs(diff) < eps) return            // 没变：保持上一次的颜色
    setTrend(diff > 0 ? "rise" : "fall")
  }, [rate, unit])
  const title = rate === null
    ? "还没有可比的两笔读数：跑一轮或点「刷新收入」之后，这里就按最近几分钟的平均一直更新"
    : `最近这一段（${since ?? "不到 1 分钟"}）赚了 $${fmtUsd(usd ?? 0)}`
      + ` → 平均 $${fmtRate(perSecond as number)}/秒`
      + `（= $${fmtRate((perSecond as number) * 60)}/分 · $${fmtRate((perSecond as number) * 3600)}/时）`
      + "；后台每 6 秒读一次余额，点「刷新收入」立刻再算一遍"

  return (
    <span
      className="flex items-baseline gap-1"
      title={
        trend === "rise" ? `${title}；比刚才快（涨，红色）`
          : trend === "fall" ? `${title}；比刚才慢（跌，绿色）`
            : title
      }
    >
      <span className="text-[10px] uppercase tracking-wide text-muted-foreground">收入</span>
      <button
        type="button"
        onClick={onOpen}
        disabled={!onOpen}
        title={onOpen ? "点一下看每个账户的收入" : undefined}
        className="disabled:cursor-default"
      >
        <AnimatedNumber
          value={rate}
          format={(v) => `$${fmtFixed(v, dp)}`}
          className={cn(
            // 固定宽度：数字滚动/位数变化时，后面的「/ 秒」「刷新收入」不会跟着左右跳
            "num inline-block min-w-[9ch] text-[13px] font-semibold",
            trend === "rise" ? "text-rise" : trend === "fall" ? "text-fall" : "brass"
          )}
        />
      </button>
      <span className="text-[10px] text-muted-foreground">/ {label}</span>
      <span className="ml-0.5 flex overflow-hidden rounded-sm border border-border"
            role="group" aria-label="收入速率的单位">
        {INCOME_UNITS.map(([key, name]) => (
          <button
            key={key}
            type="button"
            onClick={() => pick(key)}
            aria-pressed={unit === key}
            title={`按${name}显示（只影响显示，不影响算法）`}
            className={cn(
              "px-1 text-[10px] leading-4",
              unit === key
                ? "bg-accent text-foreground"
                : "text-muted-foreground hover:text-foreground"
            )}
          >
            {name}
          </button>
        ))}
      </span>
      {onRefresh && (
        <button
          type="button"
          onClick={onRefresh}
          disabled={busy}
          title="立刻读一次余额 / 收益 / 我的报价，顺带重算这个平均收入（不跑市场、不改价）"
          className="ml-0.5 flex items-center gap-0.5 rounded-sm border border-border px-1 py-[1px] text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary disabled:opacity-50"
        >
          {busy ? (
            <Loader2 aria-hidden="true" className="h-2.5 w-2.5 animate-spin" />
          ) : (
            <RefreshCw aria-hidden="true" className="h-2.5 w-2.5" />
          )}
          刷新收入
        </button>
      )}
    </span>
  )
}

export function StatusRail(props: Props) {
  const { status, snap, busy, theme, view, onView } = props
  const ai = props.ai
  const live = !!status && status.dryRun === false
  const running = busy || !!status?.running || status?.job === "running"
  const sum = snap?.summary ?? status?.lastSummary ?? null
  const rows = snap?.rows ?? []
  const paused = rows.filter((r) => r.modelEnabled === false).length
  const halted = rows.filter((r) => r.halted).length
  const dumping = rows.filter((r) => r.dumping).length
  const capped = rows.filter((r) => r.capped).length
  const darkNow = resolveTheme(theme) === "dark"

  return (
    <header className="sticky top-0 z-30 border-b border-border bg-background/95 backdrop-blur">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2">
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

        {/* 平台：多平台时切换，决策/分析/账号都只显示这一个平台 */}
        {props.platforms && props.platforms.length > 1 && (
          <div
            className="flex items-center gap-0.5 rounded-sm border border-border p-0.5"
            role="radiogroup"
            aria-label="平台"
          >
            <button
              type="button"
              role="radio"
              aria-checked={(props.platform ?? "") === ""}
              onClick={() => props.onPlatform?.("")}
              title="所有平台一起看（决策表把每条上游的行都列出来）"
              className={cn(
                "px-1.5 py-[2px] text-[11px] transition-colors",
                (props.platform ?? "") === ""
                  ? "bg-accent text-foreground"
                  : "text-muted-foreground hover:text-foreground"
              )}
            >
              全部
            </button>
            {props.platforms.map((p) => {
              const on = (props.platform ?? "") === p.slug
              return (
                <button
                  key={p.slug}
                  type="button"
                  role="radio"
                  aria-checked={on}
                  onClick={() => props.onPlatform?.(p.slug)}
                  title={`只看 ${p.slug}：${p.models} 个模型（前缀 ${p.prefix}）；当前卖法「${
                    p.strategy
                  }」${p.strategyOwn ? "（单独设的）" : "（跟全局）"}`}
                  className={cn(
                    "px-1.5 py-[2px] text-[11px] transition-colors",
                    on
                      ? "bg-primary/15 text-primary brass"
                      : "text-muted-foreground hover:text-foreground"
                  )}
                >
                  {p.slug}
                </button>
              )
            })}
          </div>
        )}

        {/* AI 开关 + 卖法（档位）：AI 接管时，卖法退成"备用方案" */}
        <div className="flex items-center gap-1">
          {ai && (
            <button
              type="button"
              role="switch"
              aria-checked={!!ai.enabled}
              disabled={!ai.usable}
              onClick={() => props.onToggleAi?.(!ai.enabled)}
              title={
                !ai.usable
                  ? `AI 还不能用：${ai.reason || "去参数页填 key / 模型 / 接口"}`
                  : ai.enabled
                    ? `AI 正在接管定价（${ai.model}）：点一下关掉，回到卖法档位`
                    : "打开 = 交给大模型定价，卖法只作备用（AI 失效时自动用它）"
              }
              className={cn(
                "rounded-sm border px-1.5 py-[2px] text-[11px] transition-colors",
                ai.enabled
                  ? "border-primary/60 bg-primary/15 text-primary brass"
                  : ai.usable
                    ? "border-border text-muted-foreground hover:border-primary/40 hover:text-foreground"
                    : "cursor-not-allowed border-border/50 text-muted-foreground/40"
              )}
            >
              AI
            </button>
          )}
          {props.strategies && props.strategies.length > 0 && (
            <div
              className={cn(
                "flex items-center gap-0.5 rounded-sm border border-border p-0.5 transition-opacity",
                ai?.enabled && "opacity-60"        // 备用方案：能改，但不是现在说了算的那个
              )}
              role="radiogroup"
              aria-label="卖法（档位）"
              title={
                ai?.enabled
                  ? "AI 接管中：卖法只是**备用**（AI 失效 / 没给出目标时才用它）"
                  : props.platform
                    ? `只改 ${props.platform} 的卖法：另一个平台的价一动不动`
                    : "改全局默认卖法（没单独设过的平台跟着它）"
              }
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
                      on
                        ? ai?.enabled
                          ? "bg-muted text-foreground"          // 备用档位：选中但不高亮
                          : "bg-primary/15 text-primary brass"
                        : "text-muted-foreground hover:text-foreground"
                    )}
                  >
                    {name}
                  </button>
                )
              })}
            </div>
          )}
        </div>

        {/* 自动 + 倒计时 / 实时 */}
        {status?.realtime ? (
          <LiveClock stats={status.realtimeStats} dryRun={status.dryRun} />
        ) : (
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
            <Countdown
              at={status?.nextRunAt}
              fallback={running ? "运行中" : status?.autoRun ? "—" : "手动"}
            />
          </div>
        )}

        {/* 动作 */}
        <div className="ml-auto flex items-center gap-1.5">
          <nav className="mr-1 hidden items-center gap-0.5 rounded-sm border border-border p-0.5 sm:flex" aria-label="视图">
            {(
              [
                ["desk", "挂单与决策"],
                ["book", "全市场"],
                ["analysis", "分析"],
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
            disabled={running}
            title="真的去市场读一遍（/market + /catalog + 各 upstream 的报价），同时把我的挂单、余额与收入重新拉一遍 —— 全程不写任何价格"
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
              disabled={running}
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

        {/* 本轮计数：单独一行（w-full 强制换行），窄屏也不会把上面的按钮挤扁 */}
        <div
          className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 border-t border-border/60 pt-1 text-[11px]"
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
          <WalletBadge balances={status?.balances} mineAge={status?.mineAge}
                       onOpen={props.onAccountsDetail} />
          <IncomeMeter
            perSecond={status?.income?.perSecond ?? sum?.incomePerSecond}
            usd={status?.income?.usd ?? sum?.incomeUsd}
            span={status?.income?.span ?? sum?.incomeSpan}
            onRefresh={props.onRefreshIncome}
            busy={props.incomeBusy}
            onOpen={props.onAccountsDetail}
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
          {!!status?.failStreak && (
            <span className="text-destructive" title="连续失败轮数">连败 {status.failStreak}</span>
          )}
          {status?.sell?.state === "running" && (
            <span className="flex items-center gap-1 brass">
              <Loader2 className="h-3 w-3 animate-spin" />
              停售 {status.sell.done}/{status.sell.total}
            </span>
          )}
        </div>

      </div>
    </header>
  )
}
