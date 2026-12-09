/**
 * 账号池：账号数量 / 在售 / 有效 / 失效（各带剩余积分）+ 耗尽 +「清除失效」。
 *
 * 数据来自 `/api/status` 的 `accounts`（后端 30 秒一刷，`/publisher/providers` 逐页 +
 * `usage-windows` 按账号取**全部**额度窗口）。计数用平台口径（`pool.routable` /
 * `valid` / `invalid` / `drained`），剩余积分按每个账号的全部窗口加起来；
 * `—` = 没读数，不是 0。
 *
 * **多平台**：我在 codebuddy-cn 有 156 个号、opencode-go 只有 1 个。两边的"剩余积分"
 * 不是同一种额度，加在一起既没意义又会误导（ocg 根本没有额度读数）。
 *   · 选了某个平台 -> 只显示这个平台的五项
 *   · 选「全部」   -> 每个平台一段，段内同样是完整五项（不跨平台相加）
 */
import { Loader2, Trash2 } from "lucide-react"

import { fmtTokens } from "@/lib/utils"
import type { PoolCat, PoolSummary } from "@/types"

/** 百分比统一一位小数：同一行里不许 `63.9%` 和 `68%` 混着出现。 */
function pctText(pct: number | null | undefined): string {
  return typeof pct === "number" ? `${pct.toFixed(1)}%` : ""
}

function readingText(remaining: number | null | undefined, pct?: number | null,
                     subject = "这些账号") {
  return remaining === null || remaining === undefined
    ? `${subject}还没有额度读数（平台没探测到 limit/used）`
    : `${subject}还剩 ${fmtTokens(remaining)} 积分${pctText(pct) ? `（${pctText(pct)}）` : ""}`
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
  /** 给了才显示「余 …」；null/undefined = 没有额度读数（显示 `—`） */
  remaining?: number | null
  pct?: number | null
  title: string
  tone?: "up" | "down" | "brass"
}) {
  // 一个账号都没有的那一类不显示「余 —」（0 个账号谈什么剩余额度）
  const hasRemaining = remaining !== undefined && value > 0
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
          余{" "}
          {remaining === null || remaining === undefined ? "—" : fmtTokens(remaining)}
          {pctText(pct) ? ` · ${pctText(pct)}` : ""}
        </span>
      )}
    </span>
  )
}

/** 一个平台（或全池）的五项：账号 / 在售 / 有效 / 失效 / 耗尽。 */
function Stats({
  slug,
  total,
  onsale,
  valid,
  invalid,
  drained,
  remaining,
  pct,
  byCat,
  prefix,
}: {
  slug?: string
  total: number
  onsale: number
  valid: number
  invalid: number
  drained: number
  remaining?: number | null
  pct?: number | null
  byCat?: Partial<Record<PoolCat, { remaining: number | null; pct: number | null }>>
  /** 多平台时显示在段首（平台名） */
  prefix?: string
}) {
  const cat = (k: PoolCat) => byCat?.[k]
  const who = slug ? `${slug} ` : ""
  return (
    <>
      {prefix && (
        <span className="text-[10px] font-medium text-foreground/80">{prefix}</span>
      )}
      <Stat
        label="账号"
        value={total}
        title={`${who}一共 ${total} 个账号；${readingText(remaining, pct, "全部账号合计")}`}
      />
      <Stat
        label="在售"
        value={onsale}
        remaining={cat("onsale")?.remaining}
        pct={cat("onsale")?.pct}
        tone="up"
        title={`${who}此刻能接单的账号数（启用 + key 有效 + 没耗尽 + 不在冷却）；${readingText(
          cat("onsale")?.remaining,
          cat("onsale")?.pct,
          "这些账号"
        )}；没有额度的账号不会被算成「在售」`}
      />
      <Stat
        label="有效"
        value={valid}
        remaining={cat("valid")?.remaining}
        pct={cat("valid")?.pct}
        title={`${who}key 检查通过的账号数（含正在耗尽、等额度重置的）；${readingText(
          cat("valid")?.remaining,
          cat("valid")?.pct,
          "这些账号"
        )}`}
      />
      <Stat
        label="失效"
        value={invalid}
        remaining={cat("invalid")?.remaining}
        pct={cat("invalid")?.pct}
        tone={invalid ? "down" : undefined}
        title={`${who}key 检查不通过的账号数；${readingText(
          cat("invalid")?.remaining,
          cat("invalid")?.pct,
          "这些账号"
        )}；可以用右边的「清除失效」一键删掉`}
      />
      <Stat
        label="耗尽"
        value={drained}
        remaining={cat("drained")?.remaining}
        pct={cat("drained")?.pct}
        tone={drained ? "brass" : undefined}
        title={`${who}被平台停用、等额度重置的账号数；${readingText(
          cat("drained")?.remaining,
          cat("drained")?.pct,
          "这些账号"
        )}`}
      />
    </>
  )
}

export function PoolBar({
  pool,
  slug,
  busy,
  onClearInvalid,
  onDetail,
}: {
  pool?: PoolSummary
  /** 只看这个平台（"" = 全部平台，按平台分组显示） */
  slug?: string
  busy?: boolean
  onClearInvalid: () => void
  /** 点「每账户」看每个平台账号的明细（总量 = 各账户之和） */
  onDetail?: () => void
}) {
  if (!pool || !pool.total) return null
  const r = (k: PoolCat) => pool.remaining[k]
  const p = (k: PoolCat) => pool.pct[k]
  const mine = slug ? (pool.upstreams ?? []).find((u) => u.slug === slug) : null
  const multi = (pool.upstreams?.length ?? 0) > 1
  // 「清除失效」作用在选中的平台上（全部时按平台逐个清）
  const invalid = mine ? mine.invalid : pool.invalid

  if (mine) {
    return (
      <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <Stats
          slug={mine.slug}
          total={mine.total}
          onsale={mine.onsale}
          valid={mine.valid}
          invalid={mine.invalid}
          drained={mine.drained}
          remaining={mine.remaining}
          pct={mine.pct}
          byCat={mine.byCat}
        />
        <button
          type="button"
          onClick={onClearInvalid}
          disabled={busy || !mine.invalid}
          className="flex items-center gap-1 rounded-sm border border-border px-1 py-[1px] text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary disabled:opacity-40"
          title={
            mine.invalid
              ? `让平台删掉 ${mine.slug} 下这 ${mine.invalid} 个失效账号（删完立刻重读账号池）`
              : "这个平台没有失效账号，不用清"
          }
        >
          {busy ? (
            <Loader2 aria-hidden="true" className="h-3 w-3 animate-spin" />
          ) : (
            <Trash2 aria-hidden="true" className="h-3 w-3" />
          )}
          清除失效{mine.invalid ? ` ${mine.invalid}` : ""}
        </button>
        {onDetail && (
          <button
            type="button"
            onClick={onDetail}
            className="rounded-sm border border-border px-1 py-[1px] text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary"
            title="这里是在售/有效/耗尽与剩余积分的合计；点一下看每个账户"
          >
            每账户
          </button>
        )}
      </span>
    )
  }

  return (
    <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
      {multi ? (
        (pool.upstreams ?? []).map((u) => (
          <span
            key={u.slug}
            className="flex flex-wrap items-baseline gap-x-2 gap-y-1 border-r border-border/60 pr-2 last:border-r-0 last:pr-0"
            title={`${u.slug}：${u.total} 个账号（在售 ${u.onsale} · 有效 ${u.valid} · 失效 ${u.invalid} · 耗尽 ${u.drained}）；${readingText(
              u.remaining,
              u.pct,
              "这些账号合计"
            )}；各平台分开算：额度不是同一种单位，不能相加`}
          >
            <Stats
              prefix={u.slug}
              slug={u.slug}
              total={u.total}
              onsale={u.onsale}
              valid={u.valid}
              invalid={u.invalid}
              drained={u.drained}
              remaining={u.remaining}
              pct={u.pct}
              byCat={u.byCat}
            />
          </span>
        ))
      ) : (
        <Stats
          total={pool.total}
          onsale={pool.onsale}
          valid={pool.valid}
          invalid={pool.invalid}
          drained={pool.drained}
          remaining={r("all")}
          pct={p("all")}
          byCat={{
            onsale: { remaining: r("onsale"), pct: p("onsale") },
            valid: { remaining: r("valid"), pct: p("valid") },
            invalid: { remaining: r("invalid"), pct: p("invalid") },
            drained: { remaining: r("drained"), pct: p("drained") },
          }}
        />
      )}
      <button
        type="button"
        onClick={onClearInvalid}
        disabled={busy || !invalid}
        className="flex items-center gap-1 rounded-sm border border-border px-1 py-[1px] text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary disabled:opacity-40"
        title={
          invalid
            ? `让平台删掉这 ${invalid} 个失效账号（有几个平台就清几个，删完立刻重读账号池）`
            : "没有失效账号，不用清"
        }
      >
        {busy ? (
          <Loader2 aria-hidden="true" className="h-3 w-3 animate-spin" />
        ) : (
          <Trash2 aria-hidden="true" className="h-3 w-3" />
        )}
        清除失效{invalid ? ` ${invalid}` : ""}
      </button>
      {onDetail && (
        <button
          type="button"
          onClick={onDetail}
          className="rounded-sm border border-border px-1 py-[1px] text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary"
          title="这里是在售/有效/耗尽与剩余积分的合计；点一下看每个账户"
        >
          每账户
        </button>
      )}
    </span>
  )
}
