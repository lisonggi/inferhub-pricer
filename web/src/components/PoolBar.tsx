/**
 * 账号池：总共 / 在售 / 冷却 / 失效 / 耗尽（带剩余积分）+「清除失效」。
 *
 * 数据来自 `/api/status` 的 `accounts`（后端 10 秒一刷，`/publisher/providers` 逐页 +
 * `usage-windows` 按账号取**全部**额度窗口）。计数用平台口径（`pool.routable` /
 * `coolingDown` / `invalid` / `drained`），积分按每个账号的全部窗口加起来；
 * 总共积分 = 在售 + 冷却 + 失效（耗尽理论上没有分，按 0 算）；`—` = 没读数，不是 0。
 * 冷却/耗尽点开看解冻时间列表。
 *
 * **多平台**：每个平台的额度单位不同，加在一起没意义：
 *   · 选了某个平台 -> 只显示这个平台的五项
 *   · 选「全部」   -> 每个平台一段，段内同样是完整五项（不跨平台相加）
 */
import { useState } from "react"
import { ChevronDown, Loader2, Trash2 } from "lucide-react"

import { fmtThawAt, fmtTokens } from "@/lib/utils"
import type { PoolCat, PoolSummary, PoolThaw } from "@/types"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"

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
  onClick,
}: {
  label: string
  value: number
  /** 给了才显示积分数；null = 没有额度读数（显示 `—`）；undefined = 不显示积分 */
  remaining?: number | null
  pct?: number | null
  title: string
  tone?: "up" | "down" | "brass"
  onClick?: () => void
}) {
  const points =
    value <= 0 || remaining === undefined
      ? ""
      : remaining === null
        ? "—"
        : `${fmtTokens(remaining)}`
  const clickable = !!(onClick && value > 0)
  const inner = (
    <>
      <span className="text-[11px] text-muted-foreground">{label}</span>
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
      {points ? <span className="num text-[11px] text-muted-foreground">· {points}</span> : null}
      {clickable ? <ChevronDown aria-hidden="true" className="h-3 w-3 text-muted-foreground" /> : null}
    </>
  )
  const cls = "inline-flex items-baseline gap-1 whitespace-nowrap"
  if (clickable) {
    return (
      <button
        type="button"
        onClick={onClick}
        title={title}
        className={cls + " cursor-pointer rounded-sm text-left hover:text-primary focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"}
      >
        {inner}
      </button>
    )
  }
  return (
    <span className={cls} title={title}>
      {inner}
    </span>
  )
}

/** 一个平台（或全池）的五项：总共 / 在售 / 冷却 / 失效 / 耗尽。 */
function Stats({
  slug,
  total,
  onsale,
  cooling,
  invalid,
  drained,
  remaining,
  pct,
  byCat,
  prefix,
  onThawClick,
}: {
  slug?: string
  total: number
  onsale: number
  cooling: number
  invalid: number
  drained: number
  remaining?: number | null
  pct?: number | null
  byCat?: Partial<Record<PoolCat, { remaining: number | null; pct: number | null }>>
  /** 多平台时显示在段首（平台名） */
  prefix?: string
  onThawClick?: (kind: "cooling" | "drained") => void
}) {
  const cat = (k: PoolCat) => byCat?.[k]
  const who = slug ? `${slug} ` : ""
  const totalRemaining = cat("all")?.remaining ?? remaining
  const totalPct = cat("all")?.pct ?? pct
  return (
    <>
      {prefix && (
        <span className="text-[10px] font-medium text-foreground/80">{prefix}</span>
      )}
      <Stat
        label="总共"
        value={total}
        remaining={totalRemaining}
        pct={totalPct}
        title={`${who}一共 ${total} 个账号；总共积分 = 在售 + 冷却 + 失效（耗尽按 0 算）；${readingText(
          totalRemaining,
          totalPct,
          "这些账号"
        )}`}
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
        )}`}
      />
      <Stat
        label="冷却"
        value={cooling}
        remaining={cat("cooling")?.remaining}
        pct={cat("cooling")?.pct}
        tone={cooling ? "brass" : undefined}
        onClick={onThawClick ? () => onThawClick("cooling") : undefined}
        title={`${who}短暂失败冷却中的账号数（额度还在，冷却结束自动回在售）；${readingText(
          cat("cooling")?.remaining,
          cat("cooling")?.pct,
          "这些账号"
        )}；点击查看解冻时间列表`}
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
        tone={drained ? "brass" : undefined}
        onClick={onThawClick ? () => onThawClick("drained") : undefined}
        title={`${who}被平台停用、等额度重置的账号数；点击查看解冻时间列表`}
      />
    </>
  )
}

export function PoolBar({
  pool,
  slug,
  busy,
  onClearInvalid,
}: {
  pool?: PoolSummary
  /** 只看这个平台（"" = 全部平台，按平台分组显示） */
  slug?: string
  busy?: boolean
  onClearInvalid: () => void
}) {
  const [thawView, setThawView] = useState<{
    kind: "cooling" | "drained"
    thaws: PoolThaw[]
    slug?: string
  } | null>(null)
  if (!pool || !pool.total) return null
  const r = (k: PoolCat) => pool.remaining[k]
  const p = (k: PoolCat) => pool.pct[k]
  const mine = slug ? (pool.upstreams ?? []).find((u) => u.slug === slug) : null
  const multi = (pool.upstreams?.length ?? 0) > 1
  // 「清除失效」作用在选中的平台上（全部时按平台逐个清）
  const invalid = mine ? mine.invalid : pool.invalid
  const showThaws = (kind: "cooling" | "drained", thaws: PoolThaw[], which?: string) => {
    setThawView({ kind, thaws: thaws || [], slug: which })
  }
  const thawList = (thawView?.thaws ?? []).filter((t) => t.kind === thawView?.kind)
  const thawTitle = thawView?.kind === "drained" ? "耗尽解冻时间" : "冷却解冻时间"
  const showPoints = thawView?.kind === "cooling"
  const num = (v: number | null | undefined) =>
    v === null || v === undefined ? "—" : v.toLocaleString("zh-CN")
  const pointsOf = (t: PoolThaw) =>
    t.remaining === null || t.remaining === undefined ||
    t.limit === null || t.limit === undefined
      ? "—"
      : `${num(t.remaining)}/${num(t.limit)}`
  const thawTotals = thawList.reduce(
    (acc, t) => {
      if (t.remaining !== null && t.remaining !== undefined &&
          t.limit !== null && t.limit !== undefined) {
        acc.remaining += t.remaining
        acc.limit += t.limit
        acc.readings += 1
      }
      return acc
    },
    { remaining: 0, limit: 0, readings: 0 }
  )
  const totalPoints = thawTotals.readings
    ? `${num(thawTotals.remaining)}/${num(thawTotals.limit)}`
    : "—"

  const dialog = (
    <Dialog open={!!thawView} onOpenChange={(v) => !v && setThawView(null)}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>
            {thawTitle}
            {thawView?.slug ? ` · ${thawView.slug}` : ""}（{thawList.length}）
          </DialogTitle>
          <DialogDescription>按解冻时间从早到晚排列</DialogDescription>
        </DialogHeader>
        {showPoints && (
          <div
            className="flex items-center justify-between rounded-md bg-muted/40 px-3 py-1.5 text-xs"
            title={`共 ${thawTotals.readings} 个账号有额度读数`}
          >
            <span className="text-muted-foreground">总剩余/总积分</span>
            <span className="num font-medium tabular-nums">{totalPoints}</span>
          </div>
        )}
        <div className="max-h-[60vh] overflow-auto rounded-md border">
          <div
            className={
              "grid gap-2 border-b bg-muted/40 px-3 py-1.5 text-[10px] text-muted-foreground " +
              (showPoints ? "grid-cols-[1fr_auto_auto]" : "grid-cols-[1fr_auto]")
            }
          >
            <span>账号</span>
            {showPoints && <span>剩余/总</span>}
            <span>解冻时间</span>
          </div>
          {thawList.length === 0 ? (
            <div className="py-6 text-center text-xs text-muted-foreground">暂无</div>
          ) : (
            thawList.map((t) => (
              <div
                key={`${t.kind}-${t.id}-${t.until}`}
                title={t.id}
                className={
                  "grid items-center gap-2 border-b px-3 py-1.5 text-xs last:border-b-0 " +
                  (showPoints ? "grid-cols-[1fr_auto_auto]" : "grid-cols-[1fr_auto]")
                }
              >
                <span className="truncate">{t.name || t.id}</span>
                {showPoints && (
                  <span className="shrink-0 tabular-nums text-muted-foreground">{pointsOf(t)}</span>
                )}
                <span className="shrink-0 tabular-nums text-muted-foreground">
                  {fmtThawAt(t.until)}
                </span>
              </div>
            ))
          )}
        </div>
      </DialogContent>
    </Dialog>
  )

  if (mine) {
    return (
      <>
        <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <Stats
            slug={mine.slug}
            total={mine.total}
            onsale={mine.onsale}
            cooling={mine.cooling}
            invalid={mine.invalid}
            drained={mine.drained}
            remaining={mine.remaining}
            pct={mine.pct}
            byCat={mine.byCat}
            onThawClick={(kind) => showThaws(kind, mine.thaws ?? [], mine.slug)}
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
        </span>
        {dialog}
      </>
    )
  }

  return (
    <>
      <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {multi ? (
          (pool.upstreams ?? []).map((u) => (
            <span
              key={u.slug}
              className="flex flex-wrap items-baseline gap-x-2 gap-y-1 border-r border-border/60 pr-2 last:border-r-0 last:pr-0"
              title={`${u.slug}：${u.total} 个账号（在售 ${u.onsale} · 冷却 ${u.cooling} · 失效 ${u.invalid} · 耗尽 ${u.drained}）；${readingText(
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
                cooling={u.cooling}
                invalid={u.invalid}
                drained={u.drained}
                remaining={u.remaining}
                pct={u.pct}
                byCat={u.byCat}
                onThawClick={(kind) => showThaws(kind, u.thaws ?? [], u.slug)}
              />
            </span>
          ))
        ) : (
          <Stats
            total={pool.total}
            onsale={pool.onsale}
            cooling={pool.cooling}
            invalid={pool.invalid}
            drained={pool.drained}
            remaining={r("all")}
            pct={p("all")}
            byCat={{
              onsale: { remaining: r("onsale"), pct: p("onsale") },
              cooling: { remaining: r("cooling"), pct: p("cooling") },
              invalid: { remaining: r("invalid"), pct: p("invalid") },
              drained: { remaining: r("drained"), pct: p("drained") },
              all: { remaining: r("all"), pct: p("all") },
            }}
            onThawClick={(kind) => showThaws(kind, pool.thaws ?? [])}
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
      </span>
      {dialog}
    </>
  )
}
