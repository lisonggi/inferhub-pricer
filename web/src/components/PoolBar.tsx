/**
 * 账号池：账号数量 / 在售 / 有效 / 失效 / 耗尽（各带剩余积分）+「清除失效」。
 *
 * 数据来自 `/api/status` 的 `accounts`（后端 30 秒一刷，`/publisher/providers` 两页）。
 * 计数用平台口径（totals），剩余积分从账号行算；`—` = 没读数，不是 0。
 */
import { Loader2, Trash2 } from "lucide-react"

import { fmtTokens } from "@/lib/utils"
import type { PoolSummary } from "@/types"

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
  remaining?: number | null
  pct?: number | null
  title: string
  tone?: "up" | "down" | "brass"
}) {
  return (
    <span className="flex items-baseline gap-1" title={title}>
      <span className="text-[10px] uppercase tracking-wide text-muted-foreground">{label}</span>
      <span
        className={
          "num text-[12px] font-semibold " +
          (tone === "up" ? "text-up" : tone === "down" ? "text-down" : tone === "brass" ? "brass" : "text-foreground")
        }
      >
        {value}
      </span>
      {remaining !== undefined && (
        <span className="num text-[10px] text-muted-foreground">
          余 {fmtTokens(remaining)}
          {typeof pct === "number" ? ` · ${pct}%` : ""}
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
  const r = (k: "onsale" | "valid" | "invalid" | "drained" | "all") => pool.remaining[k]
  const p = (k: "onsale" | "valid" | "invalid" | "drained" | "all") => pool.pct[k]
  return (
    <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <Stat
        label="账号"
        value={pool.total}
        remaining={r("all")}
        pct={p("all")}
        title={`我在这条上游一共 ${pool.total} 个账号；全部账号合计还剩 ${fmtTokens(r("all"))} 积分${
          typeof p("all") === "number" ? `（${p("all")}%）` : "（还没读到额度）"
        }`}
      />
      <Stat
        label="在售"
        value={pool.onsale}
        remaining={r("onsale")}
        pct={p("onsale")}
        tone="up"
        title={`此刻平台认定能接单的账号数（启用 + 有效 + 没耗尽 + 不在冷却）；这些账号还剩 ${fmtTokens(
          r("onsale")
        )} 积分${
          typeof p("onsale") === "number" ? `（${p("onsale")}%）` : ""
        }；没有额度的账号不会被当成「在售」`}
      />
      <Stat
        label="有效"
        value={pool.valid}
        remaining={r("valid")}
        pct={p("valid")}
        title={`key 检查通过的账号数（含正在耗尽等待重置的）；合计还剩 ${fmtTokens(r("valid"))} 积分`}
      />
      <Stat
        label="失效"
        value={pool.invalid}
        remaining={r("invalid")}
        pct={p("invalid")}
        tone={pool.invalid ? "down" : undefined}
        title={`key 检查不通过的账号数；合计还剩 ${fmtTokens(r("invalid"))} 积分（失效账号通常没有读数）`}
      />
      <Stat
        label="耗尽"
        value={pool.drained}
        remaining={r("drained")}
        pct={p("drained")}
        tone={pool.drained ? "brass" : undefined}
        title={`被平台停用、等额度重置的账号数；合计还剩 ${fmtTokens(r("drained"))} 积分`}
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
