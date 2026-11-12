import { useEffect, useState } from "react"
import {
  Activity, CircleDot, FlaskConical, KeyRound, Loader2, Pause, Play, RefreshCw, ShieldAlert,
} from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Separator } from "@/components/ui/separator"
import { Switch } from "@/components/ui/switch"
import { ThemeToggle } from "@/components/ThemeToggle"
import { fmtTime } from "@/lib/utils"
import type { Theme } from "@/lib/theme"
import type { Status } from "@/types"

interface Props {
  status: Status | null
  busy: boolean
  theme: Theme
  onThemeChange: (t: Theme) => void
  onRun: () => void
  onRefresh: () => void
  onToggleAuto: (v: boolean) => void
  onToggleMode: (live: boolean) => void
}

export function TopBar({
  status, busy, theme, onThemeChange, onRun, onRefresh, onToggleAuto, onToggleMode,
}: Props) {
  const live = status ? !status.dryRun : false

  // 本地每秒倒数：不靠轮询，状态一推过来就平滑走秒
  const [, setTick] = useState(0)
  useEffect(() => {
    if (!status?.autoRun || !status.nextRunAt) return
    const t = window.setInterval(() => setTick((n) => n + 1), 1000)
    return () => window.clearInterval(t)
  }, [status?.autoRun, status?.nextRunAt])

  const remain =
    status?.autoRun && status.nextRunAt
      ? Math.max(0, Math.round(status.nextRunAt - Date.now() / 1000))
      : null

  return (
    <header className="sticky top-0 z-30 border-b bg-background/85 backdrop-blur supports-[backdrop-filter]:bg-background/70">
      <div className="mx-auto flex max-w-[1600px] flex-wrap items-center gap-3 px-4 py-2.5">
        <div className="flex items-center gap-2.5">
          <div className="grid h-8 w-8 place-items-center rounded-lg bg-primary/15 text-primary">
            <Activity className="h-4.5 w-4.5" />
          </div>
          <div className="leading-tight">
            <div className="text-sm font-semibold">InferHub 自动调价控制台</div>
            <div className="text-[11px] text-muted-foreground">
              v{status?.version ?? "—"} · 一切以「折扣 pctOff」为准
            </div>
          </div>
        </div>

        <div className="mx-1 hidden h-8 w-px bg-border sm:block" />

        {/* 模式 */}
        <div className="flex items-center gap-2 rounded-lg border bg-card/60 px-2.5 py-1.5">
          <span className={`text-xs font-medium ${live ? "text-destructive" : "text-muted-foreground"}`}>
            {live ? "LIVE 真实改价" : "DRY-RUN 演练"}
          </span>
          <Switch checked={live} onCheckedChange={onToggleMode} aria-label="切换实盘/演练" />
        </div>

        {/* 自动 */}
        <div className="flex items-center gap-2 rounded-lg border bg-card/60 px-2.5 py-1.5">
          <span className="text-xs text-muted-foreground">自动</span>
          <Switch checked={!!status?.autoRun} onCheckedChange={onToggleAuto} aria-label="自动运行" />
          {status?.autoRun ? (
            <span className="tabular text-[11px] text-muted-foreground">
              {remain !== null
                ? status.running
                  ? "正在跑…"
                  : `${remain > 60 ? `${Math.floor(remain / 60)}m${remain % 60}s` : `${remain}s`} 后`
                : "等待中"}
            </span>
          ) : (
            <span className="text-[11px] text-muted-foreground">已暂停</span>
          )}
        </div>

        {/* key */}
        <Badge variant={status?.hasKey ? "success" : "destructive"} className="h-7 gap-1 px-2">
          <KeyRound className="h-3 w-3" />
          {status?.hasKey ? status.keyMasked : "未配置 key"}
        </Badge>

        {!status?.hasKey && (
          <Badge variant="warning" className="h-7 gap-1 px-2">
            <ShieldAlert className="h-3 w-3" />
            先在右侧填入 config 类型 key
          </Badge>
        )}
        {status?.demo && (
          <Badge variant="secondary" className="h-7 gap-1 px-2">
            <FlaskConical className="h-3 w-3" />
            DEMO 假数据
          </Badge>
        )}

        <Separator orientation="vertical" className="mx-1 hidden h-8 sm:block" />

        <div className="ml-auto flex items-center gap-2">
          <div className="hidden text-right text-[11px] leading-tight text-muted-foreground lg:block">
            <div className="flex items-center justify-end gap-1">
              <CircleDot
                className={`h-3 w-3 ${busy ? "animate-pulse-dot text-success" : "text-muted-foreground/50"}`}
              />
              最近一轮 {status?.lastTs ? fmtTime(status.lastTs) : "—"}
            </div>
            <div>
              {status?.lastSummary
                ? `${status.lastMode === "live" ? "实盘" : "演练"} · 检查 ${status.lastSummary.examined} · 改价 ${status.lastSummary.changed} · ${status.lastSummary.calls} 次调用`
                : "尚未运行"}
            </div>
          </div>
          <ThemeToggle theme={theme} onChange={onThemeChange} />
          <Button variant="outline" size="sm" onClick={onRefresh} disabled={busy}>
            <RefreshCw className={`h-3.5 w-3.5 ${busy ? "animate-spin" : ""}`} />
            刷新
          </Button>
          <Button size="sm" onClick={onRun} disabled={busy || !status?.hasKey}>
            {busy ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : live ? (
              <Play className="h-3.5 w-3.5" />
            ) : (
              <Pause className="h-3.5 w-3.5" />
            )}
            {busy ? "运行中…" : live ? "运行并改价" : "跑一轮（演练）"}
          </Button>
        </div>
      </div>
    </header>
  )
}
