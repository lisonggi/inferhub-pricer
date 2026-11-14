/**
 * 决策台：选中一行后，右边把「为什么是这个价、系统接下来想干什么」摊开。
 *
 * 不弹窗 —— 看盘的时候要能一边看行、一边看理由。
 */
import { useEffect, useState } from "react"
import { Loader2, Power, SlidersHorizontal } from "lucide-react"

import { PriceRuler } from "@/components/PriceRuler"
import { Button } from "@/components/ui/button"
import { cn, fmtPct, fmtPrice, fmtUsd, timeAgo } from "@/lib/utils"
import type { Row } from "@/types"

interface Props {
  row: Row | null
  busy: boolean
  modelCaps: Record<string, number>
  globalMax: number | undefined
  onOpenPrice: (row: Row) => void
  onSetSell: (models: string[], enabled: boolean, minutes?: number) => Promise<void>
  onClearHalt: (models: string[]) => Promise<void>
  onClearCap: (models: string[]) => Promise<void>
  /** 重新实测这几个模型的"我挂出了几家"（会自动还原价格） */
  onRecalibrate: (models: string[]) => Promise<void>
  /** 这一格正在校准 */
  probing?: boolean
  /** 数据超过这个年龄才算"那一轮真迟到了"（秒）；正常轮询间隔内的年龄只是信息 */
  lateAfter?: number
}

function Field({ label, value, tone, title }: { label: string; value: React.ReactNode; tone?: string; title?: string }) {
  return (
    <div className="flex items-baseline justify-between gap-2 border-b border-border/60 py-1" title={title}>
      <span className="text-[10px] text-muted-foreground">{label}</span>
      <span className={cn("num text-right text-[11px]", tone ?? "text-foreground")}>{value}</span>
    </div>
  )
}

function ago(seconds: number | null): string {
  if (seconds === null || seconds === undefined) return "最近没有"
  return timeAgo(seconds)
}

/** 每秒走一次的时钟（停售倒计时要活着，也别在 render 里读 Date.now）。 */
function useNow(): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(t)
  }, [])
  return now
}

export function Inspector(props: Props) {
  const { row, busy, modelCaps, globalMax } = props
  const [pauseMin, setPauseMin] = useState("3")
  const [working, setWorking] = useState(false)
  const now = useNow()

  if (!row) {
    return (
      <aside className="hidden w-[380px] shrink-0 border-l border-border px-4 py-6 text-[12px] text-muted-foreground xl:block">
        点左边任意一行，这里会摊开它的决策依据：市场主力价、我的供给、为什么不动或动多少。
      </aside>
    )
  }

  const off = row.modelEnabled === false
  // 这一行的决策有多新：决策永远用当轮现读的数据，但"当轮"也可能是几分钟前的那一轮。
  // 超过 90 秒（公开撮合簿大约 40~60 秒才刷一次）就提醒先刷新，别拿旧数看决策。
  const dataAge = row.dataAt === null || row.dataAt === undefined ? null : now / 1000 - row.dataAt
  // 迟到 = 比"自动跑间隔"还旧，说明该跑的那一轮没跑（那才是真出事）；
  // 间隔以内的年龄只是信息 —— 每行都标黄就没人看了。
  const staleData = dataAge !== null && dataAge > (props.lateAfter ?? 360)
  const lead = row.myPctOff !== null && row.refPctOff !== null ? row.myPctOff - row.refPctOff : null
  const upper = modelCaps[row.model]

  const run = async (fn: () => Promise<void>) => {
    setWorking(true)
    try {
      await fn()
    } finally {
      setWorking(false)
    }
  }

  const doSell = () =>
    run(async () => {
      const n = pauseMin === "custom" ? Number(window.prompt("停售多少分钟？0 = 一直停", "8")) : Number(pauseMin)
      if (!Number.isFinite(n) || n < 0) return
      await props.onSetSell([row.model], false, Math.round(n))
    })

  return (
    <aside className="w-full shrink-0 border-t border-border px-3 py-3 xl:h-full xl:w-[380px] xl:min-h-0 xl:overflow-y-auto xl:border-l xl:border-t-0">
      {/* 标题 */}
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="truncate text-[14px] font-semibold" title={row.model}>{row.model}</div>
          <div className="num text-[10px] text-muted-foreground">
            {row.slug} · {row.uuid || "—"}
          </div>
        </div>
        {props.probing && (
          <span
            className="flex shrink-0 items-center gap-1 rounded-sm border border-primary/60 bg-primary/10 px-1.5 py-px text-[10px] brass"
            title="正在校准这一格「我挂出了几家」：临时抬到没人出价的价位，量完自动还原"
          >
            <Loader2 aria-hidden="true" className="h-2.5 w-2.5 animate-spin" />
            校准中
          </span>
        )}
        {off && (
          <span className="shrink-0 rounded-sm border border-destructive/50 bg-destructive/[0.12] px-1.5 py-px text-[10px] text-destructive">
            停售中
          </span>
        )}
      </div>

      {/* 三个价并排 */}
      <div className="mt-3 grid grid-cols-3 gap-2">
        <div>
          <div className="text-[10px] text-muted-foreground">我的折扣</div>
          <div className={cn("num text-[22px] font-semibold leading-tight", off ? "text-muted-foreground line-through decoration-1" : "brass")}>
            {off ? "—" : fmtPct(row.myPctOff)}
          </div>
          <div className="num text-[10px] text-muted-foreground">${fmtPrice(row.myPrice)}</div>
        </div>
        <div>
          <div className="text-[10px] text-muted-foreground">市场主力</div>
          <div className="num text-[22px] font-semibold leading-tight">{fmtPct(row.refPctOff)}</div>
          <div className="num text-[10px] text-muted-foreground">{row.refUnits || 0} 家</div>
        </div>
        <div>
          <div className="text-[10px] text-muted-foreground">最低</div>
          <div className="num text-[22px] font-semibold leading-tight text-muted-foreground">{fmtPct(row.floorPctOff)}</div>
          <div className="num text-[10px] text-muted-foreground">{row.rivalUnits ?? 0} 家</div>
        </div>
      </div>

      <div className="mt-2 rounded-sm border border-border bg-card px-2 pb-1 pt-3">
        <PriceRuler my={row.myPctOff} ref={row.refPctOff} floor={row.floorPctOff} paused={off} size="lg" />
      </div>

      {lead !== null && !off && (
        <div className="mt-1.5 text-[11px] text-muted-foreground">
          我{lead > 0 ? `比主力便宜 ${lead.toFixed(1)}pp` : lead < 0 ? `比主力贵 ${Math.abs(lead).toFixed(1)}pp` : "和主力同价"}
          {row.thinUnits ? ` · 有 ${row.thinUnits} 家零星挂得比我便宜（不算市场）` : ""}
        </div>
      )}

      {/* 决策理由 */}
      <div className="mt-3">
        <div className="text-[10px] text-muted-foreground">这一轮</div>
        <p className="mt-0.5 text-[12px] leading-snug">{row.reasonText || "—"}</p>
        {row.note && <p className="mt-1 text-[10px] leading-snug text-muted-foreground">{row.note}</p>}
        {row.writeError && (
          <p className="mt-1 text-[11px] text-destructive">下发失败：{row.writeError}</p>
        )}
      </div>

      {/* 停售详情 */}
      {off && (
        <div className="mt-3 rounded-sm border border-destructive/40 bg-destructive/[0.06] p-2 text-[11px]">
          <div className="flex items-center justify-between">
            <span className="text-muted-foreground">停售时的主力价</span>
            <span className="num">{fmtPct(row.pauseRefPct)}</span>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-muted-foreground">市场回升</span>
            <span className={cn("num", (row.pauseGainedPp ?? 0) > 0 ? "text-up" : "text-muted-foreground")}>
              {row.pauseGainedPp === null ? "—" : `${row.pauseGainedPp.toFixed(1)}pp`}
            </span>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-muted-foreground">还差</span>
            <span className="num">{row.pauseReady ? "够了，正在恢复" : `${(row.pauseNeedPp ?? 0).toFixed(1)}pp`}</span>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-muted-foreground">剩余</span>
            <span className="num">
              {row.pauseUntil
                ? `${Math.max(0, Math.floor((row.pauseUntil - now / 1000) / 60))} 分 ${Math.max(0, Math.round(row.pauseUntil - now / 1000) % 60)} 秒`
                : "一直停"}
            </span>
          </div>
        </div>
      )}

      {/* 动作 */}
      <div className="mt-3 flex flex-wrap items-center gap-1.5">
        <Button size="sm" className="h-7 px-2 text-[11px]" onClick={() => props.onOpenPrice(row)}>
          手动改价
        </Button>
        {off ? (
          <Button
            size="sm"
            variant="outline"
            className="h-7 px-2 text-[11px]"
            disabled={busy || working}
            onClick={() => void run(() => props.onSetSell([row.model], true))}
          >
            恢复竞价
          </Button>
        ) : (
          <div className="flex items-center gap-1">
            <select
              value={pauseMin}
              onChange={(e) => setPauseMin(e.target.value)}
              className="h-7 rounded-sm border border-input bg-background px-1 text-[11px] text-foreground"
              aria-label="停售时长"
            >
              <option value="1">1 分钟</option>
              <option value="3">3 分钟</option>
              <option value="5">5 分钟</option>
              <option value="0">一直停</option>
              <option value="custom">自定义…</option>
            </select>
            <Button
              size="sm"
              variant="outline"
              className="h-7 px-2 text-[11px] text-destructive hover:text-destructive"
              disabled={busy || working}
              onClick={() => void doSell()}
              title="在平台上停售这个模型（不派单，到点或市场回升后自动恢复）"
            >
              <Power className="h-3 w-3" />
              停售
            </Button>
          </div>
        )}
        {row.halted && (
          <Button
            size="sm"
            variant="ghost"
            className="h-7 px-2 text-[11px] text-destructive"
            disabled={busy || working}
            onClick={() => void run(() => props.onClearHalt([row.model]))}
            title="解除系统对这一个模型的熔断"
          >
            解除熔断
          </Button>
        )}
        <Button
          size="sm"
          variant="ghost"
          className="h-7 px-2 text-[11px]"
          disabled={busy || working}
          onClick={() => void run(() => props.onRecalibrate([row.model]))}
          title="校准这一格「我挂出了几家」：临时抬到一个没人出价的价位（接不到单但不会亏钱），量完自动还原。约 2~8 次请求"
        >
          <SlidersHorizontal className="h-3 w-3" aria-hidden="true" />
          校准这一格
        </Button>
        {upper !== undefined && (
          <Button
            size="sm"
            variant="ghost"
            className="h-7 px-2 text-[11px]"
            disabled={working}
            onClick={() => void run(() => props.onClearCap([row.model]))}
            title={`清除这个模型的最高折扣，回落到全局 ${globalMax ?? "—"}%`}
          >
            <SlidersHorizontal className="h-3 w-3" />
            清除最高折扣
          </Button>
        )}
      </div>

      {/* 全部字段 */}
      <div className="mt-3">
        <Field
          label="数据读于"
          value={
            row.dataAt === null || row.dataAt === undefined
              ? "—"
              : `${timeAgo(now / 1000 - row.dataAt)}${staleData ? " · 那一轮迟到了，刷新一下" : ""}`
          }
          tone={staleData ? "text-warning" : undefined}
          title={
            "这一行的决策是拿这一刻从平台读到的价和撮合簿算的（决策永远用当轮现读的数据，" +
            "不用缓存、不用上一轮快照）。市场 40~60 秒就会变，所以真要改价之前，" +
            "点状态条上的「刷新」重算一遍最稳。"
          }
        />
        <Field
          label="档位"
          value={row.strategyLabel || "—"}
          title="卖法：惜售（比主力贵）/ 稳价（与主力并列）/ 抢单（便宜一格）/ 压价（便宜三格）/ 清仓（压过全场最低）"
        />
        <Field
          label="锚点"
          value={fmtPct(row.anchorPctOff)}
          title="这个档位该落在哪一格（折扣 %）：决策就是往这个锚点对齐，最高折扣 / 绝对底价 / 让价额度 / 熔断 才是护栏"
        />
        <Field label="官方价" value={`$${fmtPrice(row.official, 4)}`} />
        <Field label="我的挂单价" value={`$${fmtPrice(row.myPrice)}`} />
        <Field
          label="这一轮想挂"
          value={row.targetPctOff === null ? "—" : `${fmtPct(row.targetPctOff)} · $${fmtPrice(row.targetPrice)}`}
        />
        <Field label="跳了多少" value={row.deltaPp === null ? "—" : `${row.deltaPp.toFixed(1)}pp`} />
        <Field label="改价前" value={row.prevPctOff === null ? "—" : fmtPct(row.prevPctOff)} />
        <Field label="已下发" value={row.written ? "是" : "否"} />
        <Field
          label="最高折扣"
          value={`${fmtPct(row.maxPctOff)}${row.maxPctOffSource === "model" ? " · 单模型" : " · 全局"}`}
        />
        <Field label="我的有效供给" value={`${row.myUnits ?? "—"} 家（${row.myUnitsSource}）`} />
        <Field label="同档对手" value={`${row.rivalUnits ?? "—"} 家${row.rivalOver !== null ? ` · ${row.rivalOver}×` : ""}`} />
        <Field label="总供给" value={`${row.supply ?? "—"} 家`} />
        <Field label="主力档家数" value={`${row.refUnits ?? 0} 家`} />
        <Field label="零星更便宜" value={`${row.thinUnits ?? 0} 家`} />
        <Field label="次低价" value={`${fmtPct(row.secondPctOff)} · $${fmtPrice(row.second)}`} />
        <Field label="全市场最低成交" value={`${fmtPct(row.marketMinPctOff)} · $${fmtPrice(row.marketMin)}`} />
        <Field label="最近成交价" value={`${fmtPct(row.lastRatePctOff)} · $${fmtPrice(row.lastRate)}`} />
        <Field label="我上次成交" value={ago(row.lastSaleAgo)} />
        <Field
          label="这个模型 30 分钟成交"
          value={`${row.farmSales ?? 0} 笔`}
          title="只看这一个模型的成交笔数（号池的合计在表格页脚）"
        />
        <Field
          label="状态"
          value={row.stateLabel || "—"}
          title="这一行现在处于什么状态（持续的）：已对齐 / 试价中 / 手动锁 / 观察中 / 没货 / 冷却 / 熔断 / 停售 / 防砸价 / 额度用完 / 未上架 / 改价"
        />
        {row.manualUntil !== null && row.manualUntil !== undefined && (
          <Field
            label="手动锁"
            value={`还剩 ${Math.max(0, Math.ceil((row.manualUntil - now / 1000) / 60))} 分钟`}
            tone="text-warning"
            title="这个价是你手动定的：锁定期内引擎不覆盖它。到期自动回到档位；换档位会立刻解锁"
          />
        )}
        {row.trialUntil !== null && row.trialUntil !== undefined && (
          <Field
            label="试价到点"
            value={`${Math.max(0, Math.ceil((row.trialUntil - now / 1000) / 60))} 分钟后结算`}
            title="刚改过一次价：到点用成交笔数判断这次改价到底有没有用。观察窗内不再往便宜里追"
          />
        )}
        <Field
          label="本机记录收入"
          value={row.incomeTotal === null ? "—" : `$${fmtUsd(row.incomeTotal)}`}
          title="这个模型累计给我赚了多少。口径 = 自本机开始记录成交流水起（平台没有按模型的收入接口）"
        />
        <Field label="成交速率" value={row.salesRate === null ? "—" : `${row.salesRate.toFixed(2)} 笔/分`} />
        <Field label="产能" value={row.capacityFull ? "吃满" : row.util === null ? "—" : `${Math.round(row.util * 100)}%`} />
        <Field label="份额" value={row.share === null ? "—" : `${(row.share * 100).toFixed(1)}%`} />
        <Field label="对手跟降" value={row.follow === null ? "—" : `${Math.round(row.follow * 100)}%`} />
        <Field label="能接单账号" value={`${row.routable ?? "—"} / ${row.myUnitsTotal ?? "—"}`} />
        <Field
          label="上次校准"
          value={
            row.slotAge === null || row.slotAge === undefined
              ? "从没测过"
              : `${ago(row.slotAge)}${row.slotStale ? " · 已过期" : ""}`
          }
          tone={row.slotStale ? "text-warning" : undefined}
          title="上次校准「我挂出了几家」是什么时候。这个数只能靠改价 + 对账算出来（平台没有这个字段）；45 分钟后算过期"
        />
        <Field
          label="校准方式"
          value={row.slotMethod || "—"}
          title={`这一格的供给是怎么量出来的（swap=改价前后对账 / probe=校准探针）；slotCount=${row.slotCount} slotAge=${row.slotAge}`}
        />
      </div>
    </aside>
  )
}
