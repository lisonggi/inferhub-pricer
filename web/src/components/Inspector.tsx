/**
 * 决策台：选中一行后，右边把「为什么是这个价、系统接下来想干什么」摊开。
 *
 * 不弹窗 —— 看盘的时候要能一边看行、一边看理由。
 */
import { useState } from "react"
import { Loader2, Power, SlidersHorizontal } from "lucide-react"

import { PriceRuler } from "@/components/PriceRuler"
import { Button } from "@/components/ui/button"
import { cn, fmtPct, fmtPrice, fmtUsd, timeAgo } from "@/lib/utils"
import { useNow } from "@/lib/use-now"
import type { Row } from "@/types"

interface Props {
  row: Row | null
  busy: boolean
  modelCaps: Record<string, number>
  globalMax: number | undefined
  onOpenPrice: (row: Row) => void
  onSetSell: (models: string[], enabled: boolean, minutes?: number) => Promise<void>
  onClearHalt: (models: string[]) => Promise<void>
  onUnlockManual: (models: string[]) => Promise<void>
  onClearCap: (models: string[]) => Promise<void>
  /** 数据超过这个年龄才算"那一轮真迟到了"（秒）；正常轮询间隔内的年龄只是信息 */
  lateAfter?: number
  /** AI 是否在接管定价（开着时「档位」只是备用方案） */
  aiOn?: boolean
  /** 这个平台的账号数 / 在售数 + 这些账号是不是都开着全部模型 */
  usable?: { total: number; onsale: number; allModelsOn: boolean }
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

export function Inspector(props: Props) {
  const { row, busy, modelCaps, globalMax } = props
  const [pauseMin, setPauseMin] = useState("3")
  const [working, setWorking] = useState(false)
  const now = useNow()

  if (!row) {
    return (
      <aside className="hidden w-[380px] shrink-0 border-l border-border px-4 py-6 text-[12px] text-muted-foreground xl:block">
        点左边任意一行，这里会摊开它的决策依据：市场主力价、对手几家、为什么不动或动多少。
      </aside>
    )
  }

  const off = row.modelEnabled === false
  // AI 给这一行的目标（没有就是 null）。锚点来自 AI 时两者是同一个数 ——
  // 只显示一次，别把同一个价列两遍（用户报过"重复显示同一数据"）。
  const aiTarget = row.aiPctOff ?? null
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

  const unlock = () => run(async () => {
    await props.onUnlockManual([row.model])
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
          <div
            className="num text-[10px] text-muted-foreground"
            title="这个模型此刻在售（能接单）的账号数 —— 决策扣自己、算主力价用的就是这个数"
          >
            在售 {row.onsaleUnits ?? "—"} 家
          </div>
        </div>
        <div>
          <div className="text-[10px] text-muted-foreground">市场主力</div>
          <div className="num text-[22px] font-semibold leading-tight">{fmtPct(row.refPctOff)}</div>
          <div className="num text-[10px] text-muted-foreground">{row.refUnits || 0} 家</div>
        </div>
        <div>
          <div className="text-[10px] text-muted-foreground">最低</div>
          <div className="num text-[22px] font-semibold leading-tight text-muted-foreground">{fmtPct(row.floorPctOff)}</div>
          <div className="num text-[10px] text-muted-foreground">{row.floorUnits ?? 0} 家</div>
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
            <span className="num">
              {row.pauseUntil === null
                ? "等你手动恢复"
                : row.pauseReady ? "够了，正在恢复" : `${(row.pauseNeedPp ?? 0).toFixed(1)}pp`}
            </span>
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
          label={props.aiOn ? "卖法（备用）" : "档位"}
          value={row.strategyLabel || "—"}
          title={
            props.aiOn
              ? "AI 正在接管定价：卖法只是备用（AI 失效 / 没给出目标时才用它）"
              : "卖法：惜售（比主力贵）/ 稳价（与主力并列）/ 抢单（便宜一格）/ 压价（便宜三格）/ 清仓（压过全场最低）"
          }
        />
        <Field
          label={aiTarget != null ? "AI 目标（锚点）" : "锚点"}
          value={
            aiTarget == null
              ? fmtPct(row.anchorPctOff)
              : fmtPct(row.anchorPctOff) +
                (row.aiNote ? ` · ${row.aiNote}` : "") +
                (Math.abs((row.anchorPctOff ?? aiTarget) - aiTarget) > 0.05
                  ? `（AI 想 ${fmtPct(aiTarget)}，被护栏夹住）`
                  : "")
          }
          title="这一行该落在哪一格（折扣 %）：AI 接管时是 AI 给的目标，否则是卖法档位算出来的；最高折扣 / 绝对底价 / 不领跌 / 熔断 才是护栏"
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
          label="折扣范围"
          value={`${fmtPct(row.minPctOff)} ~ ${fmtPct(row.maxPctOff)}` +
            (row.maxPctOffSource === "model" || row.minPctOffSource === "model" ? " · 单模型" : " · 默认")}
        />
        <Field
          label="簿里扣掉的家数"
          value={`${row.myUnits ?? 0} 家`}
          title="这一拍从撮合簿里扣掉了我自己几家人（= 这个模型真挂出去的家数）。簿还没挂上我这次的价格时是 0 —— 那几档里的人是对手，一家都不扣"
        />
        <Field
          label="挂出去（这个模型）"
          value={
            row.listedUnits === null || row.listedUnits === undefined
              ? "还没量到"
              : `${row.listedExact ? "" : "≈"}${row.listedUnits} 家`
          }
          title={
            "这个模型**真被平台挂出去**几个号 —— 把价搬到一个空价位、看撮合簿里出现几家的那种实测。" +
            "每个模型都不一样（2026-12-02 实测 cbcn 23 个模型：22 个挂出去 297 家 = 在售数，" +
            "kimi-k3.1-pro 只有 248 家），平台没有按模型的账号数字段。" +
            "「≈」= 账号数变过 / 还在搬，按上次量到的平移算出（不是精确值）。" +
            (row.listedHow ? `\n这个数怎么来的：${row.listedHow}` : "")
          }
        />
        <Field
          label="在售号（上限）"
          value={`${row.onsaleUnits ?? "—"} 个`}
          title={
            "这条上游此刻在售（能接单）的账号数。它是「这个模型能挂出去多少号」的上限，" +
            "不是这个模型的挂单数 —— 某些号在某些模型上额度用完就没挂出去。"
          }
        />
        <Field
          label="同价对手"
          value={row.rivalsAtMine === null || row.rivalsAtMine === undefined ? "—" : `${row.rivalsAtMine} 家`}
          title={
            "跟我在同一价位上的对手有几家（簿里那一档的家数 − 这个模型真挂出去的家数）。" +
            "「—」= 不知道：簿还没挂上这次的价格，或者这一档里有多少是我的量不准"
          }
        />
        <Field
          label="簿里同价位"
          value={
            row.listedUnits === null || row.listedUnits === undefined
              ? "—"
              : `${row.listedUnits + (row.rivalsAtMine ?? 0)} 家`
          }
          title={
            "平台撮合簿里、和我同一个价位的那一批一共几家 = 这个模型真挂出去的号 + 同价对手。" +
            "还没量到挂出数时不编这个数"
          }
        />
        {props.usable && (
          <Field
            label="账号总数"
            value={`${props.usable.total} 个`}
            title={
              "这条上游我有多少个账号（含抽干的）。挂单价是按上游设的（一次写入作用于全部账号），" +
              "但平台撮合簿里只算**在售**的号 —— 所以「账号总数」不是挂单家数，" +
              "真正在比价的是上面那个「在售」和「簿里同价位」。" +
              (props.usable.allModelsOn ? "" : "有账号没开全部模型。")
            }
          />
        )}
        <Field
          label="成交 / 100 号"
          value={
            row.salesPer100 === null || row.salesPer100 === undefined
              ? "—"
              : `${row.salesPer100.toFixed(1)} 笔 / 30 分钟`
          }
          title="每 100 个号 30 分钟成交几笔（把'我有多少号'折算进成交）。AI 拿它和「实测成交」里 ★ 那一档比，判断在不在市场销量的第一梯队"
        />
        {row.learned ? (
          <Field
            label="实测成交"
            value={row.learned}
            title="自我学习：这个模型在每个价位上挂了多久、出了几单，折成单/小时；★ = 你卖出过的最好一档（市场销量的第一梯队的水平）"
          />
        ) : null}
        <Field label="最低合法档" value={`${row.floorUnits ?? "—"} 家`} />        <Field label="对手总数" value={`${row.sellers ?? "—"} 家`}
               title="对手簿里的卖家总数（已扣掉我自己、已剔掉恶意竞价）" />
        <Field label="主力档家数" value={`${row.refUnits ?? 0} 家`} />
        <Field label="零星更便宜" value={`${row.thinUnits ?? 0} 家`} />
        <Field label="次低价" value={`${fmtPct(row.secondPctOff)} · $${fmtPrice(row.second)}`} />
        <Field label="全市场最低成交" value={`${fmtPct(row.marketMinPctOff)} · $${fmtPrice(row.marketMin)}`} />
        <Field label="最近成交价" value={`${fmtPct(row.lastRatePctOff)} · $${fmtPrice(row.lastRate)}`} />
        <Field label="我上次成交" value={ago(row.lastSaleAgo)} />
        <Field
          label="这个模型 30 分钟成交"
          value={`${row.farmSales ?? 0} 笔`}
          title="只看这一个模型的成交笔数（所有模型合计在表格页脚）"
        />
        <Field
          label="状态"
          value={row.stateLabel || "—"}
          title="这一行现在处于什么状态（持续的）：已对齐 / 手动锁 / 不领跌 / 冷却 / 熔断 / 停售 / 防砸价 / 额度用完 / 未上架 / 改价"
        />
        {row.manualUntil !== null && row.manualUntil !== undefined && (
          <Field
            label="手动锁"
            value={
              <span className="flex items-center justify-end gap-1.5">
                <span>还剩 {Math.max(0, Math.ceil((row.manualUntil - now / 1000) / 60))} 分钟</span>
                <button
                  type="button"
                  disabled={busy || working}
                  onClick={() => void unlock()}
                  className="rounded-sm border border-border px-1.5 py-px text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary disabled:opacity-50"
                  title="解掉这个模型的手动锁，下一轮立刻按档位重新定价"
                >
                  解除
                </button>
              </span>
            }
            tone="text-warning"
            title="这个价是你手动定的：锁定期内引擎不覆盖它。到期自动回到档位；换档位会立刻解锁"
          />
        )}
        <Field
          label="本机记录收入"
          value={row.incomeTotal === null ? "—" : `$${fmtUsd(row.incomeTotal)}`}
          title="这个模型累计给我赚了多少。口径 = 自本机开始记录成交流水起（平台没有按模型的收入接口）"
        />
        <Field label="成交速率" value={row.salesRate === null ? "—" : `${row.salesRate.toFixed(2)} 笔/分`} />
      </div>
    </aside>
  )
}
