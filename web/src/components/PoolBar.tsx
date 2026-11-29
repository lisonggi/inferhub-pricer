/**
 * 账号池：账号数量 / 在售 / 有效 / 失效（各带剩余积分）+ 耗尽 +「清除失效」。
 *
 * 数据来自 `/api/status` 的 `accounts`（后端 30 秒一刷，`/publisher/providers` 两页）。
 * 计数用平台口径（totals），剩余积分从账号行算；`—` = 没读数，不是 0。
 *
 * **多平台必须分开显示**：我在 codebuddy-cn 有 156 个号、opencode-go 只有 1 个。
 * 两边的"剩余积分"不是同一种额度、在售口径也各算各的 —— 加在一起既没意义，
 * 还会让人以为"我只在 ocg 挂了 0 个号"。所以有两条以上上游时按平台分组显示。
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

/** 没读数就说"没有额度读数"，别把 `—` 当数字念 */
function readingText(remaining: number | null, pct?: number | null, subject = "这些账号") {
  return remaining === null || remaining === undefined
    ? `${subject}还没有额度读数（平台没探测到 limit/used）`
    : `${subject}还剩 ${fmtTokens(remaining)} 积分${pctText(pct) ? `（${pctText(pct)}）` : ""}`
}

/** 多上游：每个平台一格（不跨平台相加）。 */
function PerUpstream({ pool }: { pool: PoolSummary }) {
  return (
    <>
      {pool.upstreams.map((u) => (
        <span
          key={u.slug}
          className="flex flex-wrap items-baseline gap-x-2 gap-y-1 border-r border-border/60 pr-2 last:border-r-0 last:pr-0"
          title={[
            `${u.slug}：${u.total} 个账号（在售 ${u.onsale} · 有效 ${u.valid} · 失效 ${u.invalid} · 耗尽 ${u.drained}）`,
            readingText(u.remaining, u.pct, "这些账号合计"),
            "各平台分开算：额度不是同一种单位，不能相加",
          ].join("；")}
        >
          <span className="text-[10px] font-medium text-foreground/80">{u.slug}</span>
          <span className="num text-[12px] font-semibold text-foreground">{u.total}</span>
          <span className="text-[10px] text-muted-foreground">号</span>
          <span className="text-[10px] text-muted-foreground">在售</span>
          <span className="num text-[12px] font-semibold text-up">{u.onsale}</span>
          <span className="num text-[10px] text-muted-foreground">
            余 {fmtTokens(u.remaining)}
          </span>
          {u.invalid > 0 && (
            <span className="num text-[10px] text-down">失效 {u.invalid}</span>
          )}
          {u.drained > 0 && (
            <span className="num text-[10px] text-muted-foreground">耗尽 {u.drained}</span>
          )}
        </span>
      ))}
    </>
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
  const multi = (pool.upstreams?.length ?? 0) > 1

  return (
    <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
      {multi ? (
        <PerUpstream pool={pool} />
      ) : (
        <>
          <Stat
            label="账号"
            value={pool.total}
            title={`这条上游一共 ${pool.total} 个账号；${readingText(r("all"), p("all"), "全部账号合计")}`}
          />
          <Stat
            label="在售"
            value={pool.onsale}
            remaining={r("onsale")}
            pct={p("onsale")}
            tone="up"
            title={`此刻平台认定能接单的账号数（启用 + key 有效 + 没耗尽 + 不在冷却）；${readingText(
              r("onsale"),
              p("onsale")
            )}；没有额度的账号不会被算成「在售」`}
          />
          <Stat
            label="有效"
            value={pool.valid}
            remaining={r("valid")}
            title={`key 检查通过的账号数（含正在耗尽、等额度重置的）；${readingText(
              r("valid"),
              p("valid")
            )}`}
          />
          <Stat
            label="失效"
            value={pool.invalid}
            remaining={r("invalid")}
            tone={pool.invalid ? "down" : undefined}
            title={`key 检查不通过的账号数；${readingText(
              r("invalid"),
              p("invalid")
            )}；可以用右边的按钮一键删掉`}
          />
          <Stat
            label="耗尽"
            value={pool.drained}
            tone={pool.drained ? "brass" : undefined}
            title={`被平台停用、等额度重置的账号数；${readingText(
              r("drained"),
              p("drained")
            )}`}
          />
        </>
      )}
      <button
        type="button"
        onClick={onClearInvalid}
        disabled={busy || !pool.invalid}
        className="flex items-center gap-1 rounded-sm border border-border px-1 py-[1px] text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary disabled:opacity-40"
        title={
          pool.invalid
            ? `让平台删掉这 ${pool.invalid} 个失效账号（有几个平台就清几个，删完立刻重读账号池）`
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
