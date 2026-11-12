import { ArrowDownRight, ArrowUpRight, Gauge, Layers, Timer, TriangleAlert } from "lucide-react"

import { Card } from "@/components/ui/card"
import type { MarketSnapshot, Snapshot, Status } from "@/types"

function Stat({
  icon,
  label,
  value,
  hint,
  tone = "default",
}: {
  icon: React.ReactNode
  label: string
  value: React.ReactNode
  hint?: string
  tone?: "default" | "success" | "warning" | "destructive"
}) {
  const toneCls = {
    default: "text-foreground",
    success: "text-success",
    warning: "text-warning",
    destructive: "text-destructive",
  }[tone]
  return (
    <Card className="p-3">
      <div className="flex items-center gap-2 text-[11px] uppercase tracking-wide text-muted-foreground">
        <span className="text-muted-foreground/70">{icon}</span>
        {label}
      </div>
      <div className={`tabular mt-1 text-xl font-semibold ${toneCls}`}>{value}</div>
      {hint && <div className="mt-0.5 truncate text-[11px] text-muted-foreground">{hint}</div>}
    </Card>
  )
}

export function StatsRow({
  status,
  snap,
  market,
  view,
}: {
  status: Status | null
  snap: Snapshot | null
  market?: MarketSnapshot | null
  view?: "mine" | "market"
}) {
  if (view === "market") {
    const rows = market?.rows ?? []
    return (
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Stat
          icon={<Layers className="h-3.5 w-3.5" />}
          label="有供给模型"
          value={rows.length || "—"}
          hint="来自 /v1/models 公开目录（全部卖家挂单）"
        />
        <Stat
          icon={<Gauge className="h-3.5 w-3.5" />}
          label="最低价档很挤"
          value={market?.stats.tierGt1 ?? 0}
          hint="最低价那一档上 ≥2 家对手在卖"
        />
        <Stat
          icon={<ArrowUpRight className="h-3.5 w-3.5" />}
          label="总供给最多"
          value={rows.reduce((m, r) => Math.max(m, r.supply), 0) || "—"}
          hint="单个模型的全市场卖家数（竞争最激烈）"
        />
        <Stat
          icon={market?.stats.dump ? <TriangleAlert className="h-3.5 w-3.5" /> : <Timer className="h-3.5 w-3.5" />}
          label="疑似砸价模型"
          value={market?.stats.dump ?? 0}
          hint={market?.age != null ? `${Math.round(market.age)} 秒前拉取` : "低于官方价 0.05% 的挂单"}
          tone={market?.stats.dump ? "destructive" : "default"}
        />
      </div>
    )
  }
  const rows = snap?.rows ?? []
  const sum = snap?.summary ?? status?.lastSummary ?? null
  const willChange = sum?.would_change ?? rows.filter((r) => r.action === "set").length
  const dumps = sum?.dump_alerts ?? rows.filter((r) => r.reason === "hold_suspicious_floor").length
  const ups = rows.filter((r) => (r.deltaPp ?? 0) < 0).length
  const downs = rows.filter((r) => (r.deltaPp ?? 0) > 0).length

  return (
    <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <Stat
        icon={<Layers className="h-3.5 w-3.5" />}
        label="监控模型"
        value={rows.length || "—"}
        hint={sum ? `API 调用 ${sum.calls} 次 · ${sum.duration}s` : "点「跑一轮」开始"}
      />
      <Stat
        icon={<Gauge className="h-3.5 w-3.5" />}
        label={status?.dryRun === false ? "本轮已改价" : "待调整模型"}
        value={status?.dryRun === false ? sum?.changed ?? 0 : willChange}
        hint={`涨价 ${ups} · 让价 ${downs}${sum ? ` · 保持 ${sum.holds}` : ""}`}
        tone={willChange ? "warning" : "default"}
      />
      <Stat
        icon={<ArrowUpRight className="h-3.5 w-3.5" />}
        label="让价 / 涨价"
        value={
          <span className="flex items-center gap-1.5 text-base">
            <span className="text-success">
              <ArrowDownRight className="inline h-4 w-4" />
              {downs}
            </span>
            <span className="text-muted-foreground/40">/</span>
            <span className="text-warning">
              <ArrowUpRight className="inline h-4 w-4" />
              {ups}
            </span>
          </span>
        }
        hint="让价=更便宜抢单，涨价=收起白让的利润"
      />
      <Stat
        icon={dumps ? <TriangleAlert className="h-3.5 w-3.5" /> : <Timer className="h-3.5 w-3.5" />}
        label="异常告警"
        value={dumps}
        hint={dumps ? "有疑似恶意砸价，已拒绝跟随" : `轮询间隔 ${status?.intervalSeconds ?? "—"}s`}
        tone={dumps ? "destructive" : "default"}
      />
    </div>
  )
}
