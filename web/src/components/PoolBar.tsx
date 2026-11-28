/**
 * 账号池：账号数量 / 在售 / 有效 / 失效（各带剩余积分）+ 耗尽 +「清除失效」。
 *
 * 数据来自 `/api/status` 的 `accounts`（后端 30 秒一刷，`/publisher/providers` 两页）。
 * 计数用平台口径（totals），剩余积分从账号行算；`—` = 没读数，不是 0。
 *
 * 只显示用户要的：账号（只有数量）、在售/有效/失效（各带剩余积分）、耗尽（只有数量）。
 * 「全部账号合计还剩多少」放在「账号」的悬停提示里 —— 不然同一行会出现三次一样的「余 3.2万」。
 */
import { Loader2, Trash2 } from "lucide-react"

import { fmtTokens } from "@/lib/utils"
import type { PoolCat, PoolSummary } from "@/types"

/** 百分比统一一位小数：同一行里不许 `63.9%` 和 `68%` 混着出现。 */
function pctText(pct: number | null | undefined): string {
  return typeof pct === "number" ? `${pct.toFixed(1)}%` : ""
}

function Stat({
  label,
  value,
  remaining,
  pct,
  title,
  tone,
}: {
  label: string
  value: number
  /** 给了才显示「余 …」；null = 没有额度读数（显示 `—`） */
  remaining?: number | null
  pct?: number | null
  title: string
  tone?: "up" | "down" | "brass"
}) {
  const hasRemaining = remaining !== undefined
  const pctLabel = pctText(pct)
  return (
    <span className="flex items-baseline gap-1" title={title}>
      <span className="text-[10px] uppercase tracking-wide text-muted-foreground">{label}</span>
      <span
        className={
          "num text-[12px] font-semibold " +
          (tone === "up"
            ? "text-up"
            : tone === "down"
              ? "text-down"
              : tone === "brass"
                ? "brass"
                : "text-foreground")
        }
      >
        {value}
      </span>
      {hasRemaining && (
        <span className="num text-[10px] text-muted-foreground">
          余 {fmtTokens(remaining)}
          {pctLabel ? ` · ${pctLabel}` : ""}
        </span>
      )}
    </span>
  )
}

export function PoolBar({
  pool,
  busy,
  onClearInvalid,
}: {
  pool?: PoolSummary
  busy?: boolean
  onClearInvalid: () => void
}) {
  if (!pool || !pool.total) return null
  const r = (k: PoolCat) => pool.remaining[k]
  const p = (k: PoolCat) => pool.pct[k]

  /** 没读数就说"没有额度读数"，别把 `—` 当数字念 */
  const readingText = (k: PoolCat, subject: string) =>
    r(k) === null
      ? `${subject}还没有额度读数（平台没探测到 limit/used）`
      : `${subject}还剩 ${fmtTokens(r(k))} 积分${pctText(p(k)) ? `（${pctText(p(k))}）` : ""}`

  return (
    <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <Stat
        label="账号"
        value={pool.total}
        title={`我在这条上游一共 ${pool.total} 个账号；${readingText("all", "全部账号合计")}`}
      />
      <Stat
        label="在售"
        value={pool.onsale}
        remaining={r("onsale")}
        pct={p("onsale")}
        tone="up"
        title={`此刻平台认定能接单的账号数（启用 + key 有效 + 没耗尽 + 不在冷却）；${readingText(
          "onsale",
          "这些账号合计"
        )}；没有额度的账号不会被算成「在售」`}
      />
      <Stat
        label="有效"
        value={pool.valid}
        remaining={r("valid")}
        title={`key 检查通过的账号数（含正在耗尽、等额度重置的）；${readingText(
          "valid",
          "这些账号合计"
        )}`}
      />
      <Stat
        label="失效"
        value={pool.invalid}
        remaining={r("invalid")}
        tone={pool.invalid ? "down" : undefined}
        title={`key 检查不通过的账号数；${readingText(
          "invalid",
          "这些账号合计"
        )}；可以用右边的按钮一键删掉`}
      />
      <Stat
        label="耗尽"
        value={pool.drained}
        tone={pool.drained ? "brass" : undefined}
        title={`被平台停用、等额度重置的账号数；${readingText("drained", "这些账号合计")}`}
      />
      <button
        type="button"
        onClick={onClearInvalid}
        disabled={busy || !pool.invalid}
        className="flex items-center gap-1 rounded-sm border border-border px-1 py-[1px] text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary disabled:opacity-40"
        title={
          pool.invalid
            ? `让平台删掉这 ${pool.invalid} 个失效账号（删完立刻重读账号池）`
            : "没有失效账号，不用清"
        }
      >
        {busy ? (
          <Loader2 aria-hidden="true" className="h-3 w-3 animate-spin" />
        ) : (
          <Trash2 aria-hidden="true" className="h-3 w-3" />
        )}
        清除失效{pool.invalid ? ` ${pool.invalid}` : ""}
      </button>
    </span>
  )
}
