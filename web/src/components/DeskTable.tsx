/**
 * 挂单与决策：一屏看完「我在每个模型的价、相对市场主力在哪、系统想干什么」。
 *
 * 一行 30px。首列模型与"我"粘在左边（横向滚动也不丢上下文），其余按信息密度排。
 * 停售的行走另一套走法：不显示我的价，显示对手行情、回升进度、剩余时间与「立即恢复」。
 */
import { useMemo, useState } from "react"
import { Loader2, Power, Search, Sparkles } from "lucide-react"

import { PriceRuler } from "@/components/PriceRuler"
import { Button } from "@/components/ui/button"
import { cn, fmtPct, fmtPrice, timeAgo } from "@/lib/utils"
import { useNow } from "@/lib/use-now"
import type { Row, Snapshot, Status } from "@/types"

interface Props {
  snap: Snapshot | null
  busy: boolean
  dryRun: boolean
  selected: string | null
  onSelect: (row: Row) => void
  modelCaps: Record<string, number>
  onOpenPrice: (row: Row) => void
  onSetCaps: (models: string[], value: number) => Promise<void>
  onClearCaps: (models: string[]) => Promise<void>
  onOpenRange: (models: string[]) => void
  onUnlockManual: (models: string[]) => Promise<void>
  /** AI「立即决策」：让大模型现在就给这几个模型重新出价 */
  onAiDecide: (models: string[]) => Promise<void>
  /** 实测「这个模型真挂出去几个号」（搬价到空价位 -> 数簿 -> 搬回来） */
  onProbeListed: (models: string[]) => Promise<void>
  onClearHalt: (models: string[]) => Promise<void>
  onSetSell: (models: string[], enabled: boolean, minutes?: number) => Promise<void>
  sellJob?: Status["sell"]
  probeJob?: Status["probe"]
  /** AI 决策的状态（开没开 / 上次问到没 / 多少模型有 AI 目标） */
  ai?: Status["ai"]
  /** 撮合簿上一次读到的时刻（界面自己算"几秒前"，每秒走） */
  deskTs?: number | null
}

/** AI 思考等级 -> 界面上的字（悬停提示里用） */
const THINKING_LABEL: Record<string, string> = {
  default: "默认",
  off: "关闭",
  low: "低",
  medium: "中",
  high: "高",
}

/** 数据年龄：每秒自己走，只让这一小块重渲染（整张表不跟着刷新）。 */
function DataAge({ deskTs, snapTs }: { deskTs?: number | null; snapTs?: number | null }) {
  const now = useNow() / 1000
  const ts = deskTs ?? snapTs
  if (!ts) return null
  const decided = snapTs
    ? new Date(snapTs * 1000).toLocaleTimeString("zh-CN", { hour12: false })
    : "—"
  return (
    <span
      className="num"
      title={`市场数字：${new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false })} 读到（后台每 3 秒读一次撮合簿）；这一份决策算于 ${decided}`}
    >
      数据 {timeAgo(now - ts)}
    </span>
  )
}

/** 决策理由：颜色只从 reasonKind 推导，不看原因码（前端不抄后端枚举）。 */
function KindTag({ kind, deltaPp, label }: {
  kind: Row["reasonKind"]
  deltaPp: number | null
  label: string
}) {
  const cls =
    kind === "safety" || kind === "paused"
      ? "border-destructive/50 bg-destructive/[0.12] text-destructive"
      : kind === "capped"
        ? "border-warning/50 bg-warning/[0.12] text-warning"
        : kind === "action"
          ? // deltaPp = 我的折扣 − 目标折扣：> 0 是折扣变小 = 抬价（绿），< 0 是让价（红）
            (deltaPp ?? 0) > 0
            ? "border-success/40 bg-success/10 text-up"
            : "border-destructive/40 bg-destructive/10 text-down"
          : "border-border bg-muted text-muted-foreground"
  // 短词由后端给（actionLabel）—— 前端不再自己把 reasonKind 映射成"熔断"
  return <span className={cn("shrink-0 rounded-sm border px-1 py-px text-[10px]", cls)}>
    {label}
  </span>
}

/** 「这一行现在是什么状态」—— 和"这一轮做了什么"分开。字都是后端给的（stateLabel）。 */
function StateBadge({ r }: { r: Row }) {
  const now = useNow()
  const label = r.stateLabel || ""
  if (!label || label === "改价" || label === "不动") return null
  // 只有"手动锁"有到点时间，其余是持续状态（停售 / 熔断 / 不领跌 …）
  const until = label === "手动锁" ? r.manualUntil : null
  let left = ""
  if (until) {
    const s = Math.max(0, Math.round(until - now / 1000))
    left = ` ${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`
  }
  const cls =
    r.reasonKind === "safety" || r.reasonKind === "paused"
      ? "border-destructive/50 bg-destructive/[0.12] text-destructive"
      : r.reasonKind === "capped" || label === "手动锁" || label === "冷却"
        ? "border-warning/50 bg-warning/[0.12] text-warning"
        : "border-border bg-muted text-muted-foreground"
  return (
    <span
      className={cn("num shrink-0 rounded-sm border px-1 text-[9px]", cls)}
      title={r.reasonText}
    >
      {label}
      {left}
    </span>
  )
}

function Num({ children, strong, tone }: { children: React.ReactNode; strong?: boolean; tone?: string }) {  return (
    <span className={cn("num block text-right leading-tight", strong ? "text-[13px] font-semibold" : "text-[12px]", tone)}>
      {children}
    </span>
  )
}

/**
 * 停售行在「我的折扣」这一格：列宽只有 92px，所以只放三行短数。
 * 完整说明在「决策」列（后端给的 reasonText），这里不重复 —— 重复就会把一列撑爆。
 */
function PauseCell({ r }: { r: Row }) {
  const now = useNow()
  const blocked = (r.pauseBlocked ?? "").trim()
  const left = r.pauseUntil ? Math.max(0, Math.round(r.pauseUntil - now / 1000)) : null
  const gained = r.pauseGainedPp
  const ready = r.pauseReady === true
  return (
    <div className="flex flex-col items-end gap-px whitespace-nowrap leading-tight"
         title={blocked || r.reasonText}>
      <span className="rounded-sm border border-destructive/50 bg-destructive/[0.12] px-1 text-[10px] text-destructive">
        停售
      </span>
      <span className={cn("num text-[10px]", ready ? "text-up" : "text-muted-foreground")}>
        {blocked
          ? "套餐不提供"
          : gained === null
            ? "等行情"
            : ready
              ? `恢复中 +${gained.toFixed(1)}`
              : gained > 0
                ? `+${gained.toFixed(1)}pp`
                : gained < 0
                  ? `−${Math.abs(gained).toFixed(1)}pp`
                  : "没动"}
      </span>
      {!blocked && (
        <span className="num text-[10px] text-muted-foreground">
          {left === null ? "一直停" : `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`}
        </span>
      )}
    </div>
  )
}

export function DeskTable(props: Props) {
  const { snap, busy, dryRun, selected, modelCaps, sellJob, probeJob } = props
  const [q, setQ] = useState("")
  const [onlyChanges, setOnlyChanges] = useState(false)
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [confirmAll, setConfirmAll] = useState(false)
  const [pauseMin, setPauseMin] = useState("3")
  const [working, setWorking] = useState(false)

  const rows = useMemo(() => {
    let list = snap?.rows ?? []
    if (onlyChanges) list = list.filter((r) => r.action === "set")
    if (q.trim()) {
      const s = q.trim().toLowerCase()
      list = list.filter((r) => r.model.toLowerCase().includes(s))
    }
    // 需调整的排前面（要动手的先看见），其余按模型名
    return [...list].sort((a, b) =>
      a.action === b.action ? a.model.localeCompare(b.model) : a.action === "set" ? -1 : 1
    )
  }, [snap, q, onlyChanges])

  // 快照换了以后，已经不存在的模型自动从选择里掉出去（渲染期派生，不用 effect）
  const liveModels = useMemo(() => new Set((snap?.rows ?? []).map((r) => r.model)), [snap])
  const chosen = useMemo(
    () => new Set([...picked].filter((m) => liveModels.has(m))),
    [picked, liveModels]
  )

  const pausedCount = rows.filter((r) => r.modelEnabled === false).length
  // 「熔断」= 真的在熔断期里（可解除）。防砸价 / 额度用完 / 价格异常 只是"这一轮被拒绝"，
  // 拿 reasonKind === "safety" 当熔断计数，就会得到一个点了没用的按钮。
  const haltCount = rows.filter((r) => r.halted).length
  // 「手动锁」= 手动改价后引擎暂不覆盖的窗口（可以提前解掉）
  const nowSec = Date.now() / 1000
  const lockedRow = (r: Row) =>
    r.manualUntil !== null && r.manualUntil !== undefined && r.manualUntil > nowSec
  const manualCount = rows.filter(lockedRow).length
  const dumpingCount = rows.filter((r) => r.dumping).length
  // 折扣范围和市场主力价打架的模型：下限比主力价还"便宜"（pctOff 更大）——
  // 引擎被迫一直往那个方向压，市场那头跟不上，于是改了又改。
  const conflictRows = rows.filter(
    (r) =>
      r.minPctOff != null &&
      r.refPctOff != null &&
      r.refPctOff > 0 &&
      r.minPctOff - r.refPctOff >= 1 &&
      r.modelEnabled !== false
  )
  const cappedRows = rows.filter((r) => r.capped)
  const sum = snap?.summary
  const capCount = Object.keys(modelCaps ?? {}).length

  const toggle = (model: string) =>
    setPicked((prev) => {
      const next = new Set(prev)
      if (next.has(model)) next.delete(model)
      else next.add(model)
      return next
    })

  const allPicked = rows.length > 0 && chosen.size === rows.length

  const run = async (fn: () => Promise<void>) => {
    setWorking(true)
    try {
      await fn()
    } finally {
      setWorking(false)
    }
  }

  const minutes = (): number | null => {
    if (pauseMin !== "custom") return Number(pauseMin)
    const raw = window.prompt("停售多少分钟？0 = 一直停（只能手动恢复）", "8")
    if (raw === null) return null
    const n = Number(raw)
    if (!Number.isFinite(n) || n < 0) return null
    return Math.round(n)
  }

  const sell = (models: string[], choice = pauseMin) =>
    run(async () => {
      const m = choice === pauseMin ? minutes() : Number(choice)
      if (m === null) return
      await props.onSetSell(models, false, m)
      setPicked(new Set())
    })

  const locked = busy || working || sellJob?.state === "running" || probeJob?.state === "running"

  return (
    <section className="flex min-h-0 flex-1 flex-col">
      {/* 工具条：搜索 + 批量动作。都做成一条控台，不堆卡片。 */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-b border-border bg-card px-3 py-1.5 text-[11px]">
        <div className="relative">
          <Search className="pointer-events-none absolute left-1.5 top-1/2 h-3 w-3 -translate-y-1/2 text-muted-foreground" />
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            type="search"
            name="model-filter"
            autoComplete="off"
            spellCheck={false}
            className="h-6 w-36 rounded-sm border border-input bg-background pl-6 pr-1.5 text-[11px] focus-visible:border-primary"
            aria-label="搜索模型"
            placeholder="搜索模型…"
          />
        </div>
        <label className="flex cursor-pointer items-center gap-1.5 text-muted-foreground">
          <input
            type="checkbox"
            className="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
            checked={onlyChanges}
            onChange={(e) => setOnlyChanges(e.target.checked)}
          />
          只看待改
        </label>

        <span className="h-4 w-px bg-border" />

        <label className="flex items-center gap-1 text-muted-foreground">
          停多久
          <select
            value={pauseMin}
            onChange={(e) => {
              const v = e.target.value
              if (v === "custom") {
                const m = minutes()
                if (m !== null) setPauseMin(String(m))
                return
              }
              setPauseMin(v)
            }}
            className="h-6 rounded-sm border border-input bg-background px-1 text-[11px] text-foreground"
            title="到点自动恢复；「一直停」要你手动点恢复"
          >
            <option value="1">1 分钟</option>
            <option value="3">3 分钟</option>
            <option value="5">5 分钟</option>
            <option value="0">一直停</option>
            <option value="custom">自定义…</option>
            {!["0", "1", "3", "5", "custom"].includes(pauseMin) && (
              <option value={pauseMin}>{pauseMin} 分钟</option>
            )}
          </select>
        </label>
        <Button
          size="sm"
          variant="outline"
          className="h-6 px-2 text-[11px]"
          disabled={locked || chosen.size === 0}
          onClick={() => void sell([...picked])}
          title="把这些模型在平台上停售（不派单），到点或市场回升后自动恢复竞价"
        >
          停售选中 {chosen.size || ""}
        </Button>
        <Button
          size="sm"
          variant="outline"
          className="h-6 px-2 text-[11px]"
          disabled={locked || chosen.size === 0}
          onClick={() => void run(async () => {
            await props.onSetSell([...picked], true)
            setPicked(new Set())
          })}
        >
          恢复选中
        </Button>
        <Button
          size="sm"
          variant="outline"
          className={cn(
            "h-6 px-2 text-[11px] text-destructive hover:text-destructive",
            confirmAll && "border-destructive bg-destructive/10"
          )}
          disabled={locked || rows.length === 0}
          onClick={() => {
            if (!confirmAll) {
              setConfirmAll(true)
              window.setTimeout(() => setConfirmAll(false), 4000)
              return
            }
            setConfirmAll(false)
            void sell([])
          }}
          title="现在在卖的模型全部停售（按上面的时长）。第一次点只是问你一句，再点一次才执行"
        >
          <Power className="h-3 w-3" aria-hidden="true" />
          {confirmAll ? `${rows.length} 个全部停售？再点一次` : "全部停售"}
        </Button>
        <Button
          size="sm"
          variant="outline"
          className="h-6 px-2 text-[11px]"
          disabled={locked || pausedCount === 0}
          onClick={() => void run(() => props.onSetSell([], true))}
        >
          全部恢复 {pausedCount || ""}
        </Button>

        <span className="h-4 w-px bg-border" />

        <label className="flex items-center gap-1 text-muted-foreground">
          折扣范围
          <Button
            size="sm"
            variant="outline"
            className="h-6 px-2 text-[11px]"
            disabled={working}
            onClick={() => props.onOpenRange([...picked])}
            title="最低/最高折扣：选中几个就设几个，一个没选 = 全部"
          >
            设置{chosen.size ? ` ${chosen.size}` : ""}
          </Button>
          <Button
            size="sm"
            variant="ghost"
            className="h-6 px-1.5 text-[11px]"
            disabled={working || capCount === 0}
            onClick={() => void run(() => props.onClearCaps([]))}
            title={`清掉全部 ${capCount} 个模型单独设的折扣范围，回落到默认值`}
          >
            清除 {capCount || ""}
          </Button>
        </label>

        {cappedRows.length > 0 && (
          <Button
            size="sm"
            variant="ghost"
            className="h-6 px-1.5 text-[11px] text-warning"
            disabled={working}
            onClick={() => void run(() => props.onSetCaps(cappedRows.map((r) => r.model), 99.9))}
            title="这些模型想再便宜一点，但已经顶到自己的最高折扣了"
          >
            封顶的 {cappedRows.length} 个 → 放到 99.9%
          </Button>
        )}
        {haltCount > 0 && (
          <Button
            size="sm"
            variant="ghost"
            className="h-6 px-1.5 text-[11px] text-destructive"
            disabled={working}
            onClick={() => void run(() => props.onClearHalt([]))}
            title="把所有模型的熔断都解掉，下一轮立刻恢复改价（熔断 = 连续同向改价触发，默认 30 分钟）"
          >
            解除熔断 {haltCount}
          </Button>
        )}
        {manualCount > 0 && (
          <Button
            size="sm"
            variant="ghost"
            className="h-6 px-1.5 text-[11px] text-warning"
            disabled={working}
            onClick={() => void run(() => props.onUnlockManual([]))}
            title="把手动锁全部解掉，下一轮立刻按档位重新定价（不然要等 15 分钟自动过期）"
          >
            解除手动锁 {manualCount}
          </Button>
        )}
        {conflictRows.length > 0 && (
          <span
            className="text-[11px] text-destructive"
            title={
              "你的「折扣范围」和市场主力价对不上：这些模型的折扣下限比市场主力价还高，\n" +
              "引擎只能把价往那个方向压（数字越大 = 价格越便宜），市场那头跟不上。\n" +
              "结果就是：改了又改、撮合簿来不及刷（显示'簿里没我'）、让价额度被吃光、账号额度烧穿。\n" +
              `冲突的模型：${conflictRows.slice(0, 5).map((r) => r.model.split("/").pop()).join("、")}` +
              (conflictRows.length > 5 ? `…（共 ${conflictRows.length} 个）` : "") +
              "\n要按市场定价就清掉这些单模型范围（右边「折扣范围」里可清）。"
            }
          >
            折扣范围压着市场 {conflictRows.length} 个
          </span>
        )}
        {dumpingCount > 0 && (
          <span
            className="text-[11px] text-destructive"
            title="有人挂出离谱低价（低于恶意砸价线），这些模型我不跟。不是熔断，下一轮会自己重判，没有需要解除的"
          >
            防砸价 {dumpingCount} 个（不跟）
          </span>
        )}

        <span className="ml-auto flex items-center gap-2 text-muted-foreground">
          <Button
            size="sm"
            variant="outline"
            className="h-6 px-2 text-[11px]"
            disabled={working || probeJob?.state === "running"}
            onClick={() => void run(() => props.onProbeListed(chosen.size ? [...chosen] : []))}
            title={
              "实测「这个模型真挂出去几个号」：把价搬到一个本来没人、而且比现价更贵的价位，" +
              "数平台撮合簿里出现几家，再自动搬回来（约 2 分钟，期间不会抢到单）。\n" +
              "为什么要量：平台没有按模型的账号数字段 —— 每个号都说 available，但簿里只算挂出去的那些。" +
              "\n实测是测量不是定价：会**绕过你自己的折扣区间**（只守平台硬限制和绝对底价），" +
              "演练模式下也会真的改价再改回来 —— 不改价就量不出来。" +
              "\n只勾了模型就只测勾选的，没勾就测当前平台全部。"
            }
          >
            {probeJob?.state === "running" ? `实测中 ${probeJob.done}/${probeJob.total}` : "实测挂出数"}
          </Button>
          {props.ai?.enabled && (
            <>
              <Button
                size="sm"
                variant="outline"
                className="h-6 px-2 text-[11px]"
                disabled={working || props.ai.job === "running"}
                onClick={() => void run(() => props.onAiDecide([]))}
                title="让大模型现在就把全部模型重新算一遍（不等 2 分钟的定时刷新），下一拍价格跟上"
              >
                {props.ai.job === "running" ? "决策中…" : "全部立即决策"}
              </Button>
              <span
                className={cn(
                  "flex items-center gap-1",
                  props.ai.degraded || props.ai.jobError || (props.ai.error && props.ai.count === 0)
                    ? "text-warning"
                    : "text-up"
                )}
                title={
                  props.ai.jobError
                    ? `立即决策失败：${props.ai.jobError}\n价格照旧（不会因为 AI 失败而停卖）`
                    : props.ai.degraded
                      ? `AI 已经 ${Math.round((props.ai.age ?? 0) / 60)} 分钟没给出新目标：\n` +
                        `价格还在用最后一次目标（最多 15 分钟），之后由卖法档位接管`
                      : props.ai.error
                        ? `AI 最近一次没拿全结果：${props.ai.error}\n` +
                          `仍在用已经拿到的 ${props.ai.count} 个目标（价格不会因此停）`
                        : `AI 决策：${props.ai.model}（思考 ${THINKING_LABEL[props.ai.thinking ?? "default"] ?? "默认"}）` +
                          ` · 已有 ${props.ai.count} 个模型的目标价\n目标：${props.ai.prompt}`
                }
              >
                <Sparkles className="h-3 w-3" aria-hidden="true" />
                AI {props.ai.count < rows.length ? `${props.ai.count}/${rows.length}` : props.ai.count}
                {props.ai.degraded && " · 失效"}
              </span>
            </>
          )}
          {snap?.partial && <span className="brass">更新中 {rows.length} 个</span>}
          {sellJob?.state === "running" && (
            <span className="flex items-center gap-1 brass">
              <Loader2 className="h-3 w-3 animate-spin" />
              停售 {sellJob.done}/{sellJob.total}
            </span>
          )}
          <DataAge deskTs={props.deskTs} snapTs={snap?.ts ?? null} />
        </span>
      </div>

      {/* 表体 */}
      <div className="min-h-0 flex-1 overflow-auto">
        <table className="w-full min-w-[1120px] table-fixed border-separate border-spacing-0 text-left" aria-label="我的挂单与这一轮的决策">
          <thead className="sticky top-0 z-20">
            <tr className="desk-head text-[10px] font-normal text-muted-foreground">
              <th scope="col" className="sticky left-0 z-20 w-7 desk-head px-1.5 py-1.5">
                <input
                  type="checkbox"
                  className="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
                  checked={allPicked}
                  onChange={() => setPicked(allPicked ? new Set() : new Set(rows.map((r) => r.model)))}
                  aria-label="全选"
                />
              </th>
              <th scope="col" className="sticky left-7 z-20 w-[240px] desk-head px-2 py-1.5 font-normal">模型</th>
              <th scope="col" className="w-[92px] px-2 py-1.5 text-right font-normal">我的折扣</th>
              <th scope="col" className="w-[116px] px-2 py-1.5 font-normal">
                <span aria-hidden="true">价尺（贵 → 便宜）</span>
                <span className="sr-only">我、市场主力、最低价的相对位置</span>
              </th>
              <th scope="col" className="w-[86px] px-2 py-1.5 text-right font-normal">主力价</th>
              <th scope="col" className="w-[74px] px-2 py-1.5 text-right font-normal">最低</th>
              <th scope="col" className="w-[86px] px-2 py-1.5 text-right font-normal">
                对手总数
              </th>
              <th scope="col" className="w-[300px] px-2 py-1.5 font-normal">决策</th>
              <th scope="col" className="w-[116px] px-2 py-1.5 text-right font-normal">动作</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const isOff = r.modelEnabled === false
              const isSel = selected === r.model
              const upper = modelCaps[r.model]
              return (
                <tr
                  key={r.model}
                  onClick={() => props.onSelect(r)}
                  className={cn(
                    "group cursor-pointer border-b border-border/70 text-[12px] hover:bg-accent/50",
                    isSel && "desk-row-selected"
                  )}
                >
                  <td className="desk-pin sticky left-0 z-10 px-1.5 py-[6px]" onClick={(e) => e.stopPropagation()}>
                    <input
                      type="checkbox"
                      className="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
                      checked={chosen.has(r.model)}
                      onChange={() => toggle(r.model)}
                      aria-label={`选择 ${r.model}`}
                    />
                  </td>

                  {/* 模型（粘左）：底色/悬停/选中全部由 .desk-pin 一处决定（见 index.css），
                      这里不许再写任何 bg-*，否则又会盖住行高亮。 */}
                  <td className="desk-pin sticky left-7 z-10 px-2 py-[6px]">
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        translate="no"
                        onClick={(e) => {
                          e.stopPropagation()
                          props.onSelect(r)
                        }}
                        className="max-w-[190px] truncate text-left font-medium hover:underline"
                        title="在右栏查看这个模型的决策依据"
                        aria-label={`查看 ${r.model} 的决策依据`}
                      >
                        {r.model}
                      </button>
                      {/* 停售 / 已对齐 / 不领跌 / 手动锁 … 都由 StateBadge 显示（字是后端给的） */}
                      {upper !== undefined && (
                        <span className="num text-[9px] text-muted-foreground" title="这个模型单独设了最高折扣">
                          ≤{upper}%
                        </span>
                      )}
                      <StateBadge r={r} />
                    </div>
                  </td>

                  {/* 我的折扣：这一格放折扣 + **这个模型真挂出去几个号**（价格挪到 tooltip） */}
                  <td className="px-2 py-[6px]">
                    {isOff ? <PauseCell r={r} /> : (
                      <>
                        <Num strong tone={r.written ? "brass" : undefined}>
                          {fmtPct(r.myPctOff)}
                        </Num>
                        <span
                          className="num block text-right text-[10px] text-muted-foreground"
                          title={
                            (r.listedUnits === null || r.listedUnits === undefined
                              ? `还没量到「这个模型真挂出去几个号」。\n` +
                                `我在这条上游在售 ${r.onsaleUnits ?? "—"} 个号 —— 那是**上限**，\n` +
                                `每个模型的额度不一样，能挂出去多少是平台按模型算的。\n` +
                                `（实测：同一个上游 305 个在售号，deepseek-v4.1-flash 挂出去 305 家，` +
                                `kimi-k3.1-pro 只挂出去 214 家。平台没有按模型的账号数字段。）`
                              : `这个模型真被平台挂出去 ${r.listedUnits} 家号` +
                                (r.listedExact ? "" : `（上限：簿里那一档只有这么多）`) +
                                `\n怎么来的：${r.listedHow || "—"}` +
                                `\n在售 ${r.onsaleUnits ?? "—"} 个号是上限（含这个模型上没挂出去的号）`) +
                            (r.rivalsAtMine === null || r.rivalsAtMine === undefined
                              ? `\n同价对手：不知道（簿里那一档拆不开，可能全是我）`
                              : `\n同一价位上还有 ${r.rivalsAtMine} 个对手`) +
                            `\n挂单价 $${fmtPrice(r.myPrice)} / 百万 token`
                          }
                        >
                          {r.listedUnits === null || r.listedUnits === undefined ? (
                            <>
                              {r.onsaleUnits ?? "—"} 家上限
                            </>
                          ) : (
                            <>
                              {r.listedExact ? `${r.listedUnits} 家` : `≈${r.listedUnits} 家`}
                            </>
                          )}
                          {r.bookSynced === false ? (
                            <span className="text-destructive"> · 簿里没我</span>
                          ) : null}
                        </span>
                      </>
                    )}
                  </td>

                  {/* 价尺 */}
                  <td className="px-2 py-[6px]">
                    <PriceRuler
                      my={r.myPctOff}
                      ref={r.refPctOff}
                      floor={r.floorPctOff}
                      paused={isOff}
                      ariaHidden
                    />
                  </td>

                  {/* 主力价 */}
                  <td className="px-2 py-[6px]">
                    <Num>{fmtPct(r.refPctOff)}</Num>
                    <span className="num block text-right text-[10px] text-muted-foreground">
                      {r.refUnits || 0} 家
                    </span>
                  </td>

                  {/* 最低价 */}
                  <td className="px-2 py-[6px]">
                    <Num>{fmtPct(r.floorPctOff)}</Num>
                    <span className="num block text-right text-[10px] text-muted-foreground">
                      {r.floorUnits ?? 0} 家
                    </span>
                  </td>

                  {/* 对手总数：整个对手簿一共几家（已扣掉我、已剔恶意竞价） */}
                  <td className="px-2 py-[6px]">
                    <span className="num block text-right" title="对手簿里的卖家总数（已扣掉我自己、已剔掉恶意竞价）">
                      {r.sellers ?? "—"}
                    </span>
                  </td>

                  {/* 决策 */}
                  <td className="min-w-0 px-2 py-[6px]">
                    <div className="flex min-w-0 items-center gap-1.5">
                      <KindTag kind={r.reasonKind} deltaPp={r.deltaPp} label={r.actionLabel || "不动"} />
                      <span className="min-w-0 flex-1 truncate text-[11px] text-muted-foreground" title={`${r.reasonText}\n${r.note || ""}`}>
                        {r.reasonText}
                      </span>
                    </div>
                  </td>

                  {/* 动作 */}
                  <td className="px-2 py-[6px]" onClick={(e) => e.stopPropagation()}>
                    <div className="flex items-center justify-end gap-1 whitespace-nowrap">
                      {isOff ? (
                        <button
                          type="button"
                          onClick={() => void run(() => props.onSetSell([r.model], true))}
                          disabled={locked}
                          className="rounded-sm border border-border px-1.5 py-px text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary disabled:opacity-50"
                          title={
                            (r.pauseBlocked ?? "").trim()
                              ? `${r.pauseBlocked}\n换套餐后点这里手动恢复`
                              : "立刻恢复竞价（按当前市场重新定价）"
                          }
                        >
                          恢复
                        </button>
                      ) : (
                        <>
                          {r.deltaPp !== null && r.deltaPp !== 0 && (
                            <span className={cn("num text-[10px]", r.deltaPp > 0 ? "text-up" : "text-down")}>
                              {r.deltaPp > 0 ? "−" : "+"}
                              {Math.abs(r.deltaPp).toFixed(1)}pp
                            </span>
                          )}
                          {lockedRow(r) && (
                            <button
                              type="button"
                              onClick={() => void run(() => props.onUnlockManual([r.model]))}
                              disabled={locked}
                              className="rounded-sm border border-border px-1.5 py-px text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary disabled:opacity-50"
                              title="解掉这个模型的手动锁，下一轮立刻按档位重新定价"
                            >
                              解锁
                            </button>
                          )}
                          {props.ai?.enabled && (
                            <button
                              type="button"
                              onClick={() => void run(() => props.onAiDecide([r.model]))}
                              disabled={locked || props.ai.job === "running"}
                              className="rounded-sm border border-border px-1.5 py-px text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary disabled:opacity-50"
                              title="让大模型现在就给这个模型重新出价（不等定时刷新），下一拍价格跟上"
                            >
                              立即决策
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => props.onOpenPrice(r)}
                            className="rounded-sm border border-border px-1.5 py-px text-[10px] text-muted-foreground hover:border-primary/60 hover:text-primary"
                            title="手动改这个模型的折扣，或设它的折扣范围"
                          >
                            手动改价
                          </button>
                        </>
                      )}
                    </div>
                  </td>
                </tr>
              )
            })}
            {rows.length === 0 && (
              <tr>
                <td colSpan={9} className="px-3 py-10 text-center text-[12px] text-muted-foreground">
                  {snap ? "没有匹配的模型" : "还没有数据：点右上角「刷新」读一遍市场"}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {/* 页脚：本轮账目 */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-border px-3 py-1 text-[10px] text-muted-foreground">
        <span>检查 <b className="num text-foreground">{sum?.examined ?? 0}</b></span>
        <span title="这一轮真的改完的模型数（状态条上的「已改」是同一个数）">
          已改 <b className="num text-foreground">{sum?.changed ?? 0}</b>
        </span>
        <span>调用 <b className="num text-foreground">{sum?.calls ?? 0}</b></span>
        <span>耗时 <b className="num text-foreground">{sum?.duration ?? 0}s</b></span>
        <span>不动 <b className="num text-foreground">{sum?.holds ?? 0}</b></span>
        {sum?.salesWindow !== undefined && (
          <span title="最近 30 分钟我所有模型加起来的成交笔数（不区分模型）">
            近 30 分钟成交{" "}
            <b className="num text-foreground">{sum.salesWindow ?? 0}</b> 笔
          </span>
        )}
        {(sum?.mismatch ?? 0) > 0 && (
          <span className="text-destructive">回读不一致 <b className="num">{sum?.mismatch}</b></span>
        )}
        <span className="ml-auto">
          折扣越大越便宜 · 我 95.2% 对手 95.1% = 我比他便宜 0.1pp
        </span>
      </div>
    </section>
  )
}
