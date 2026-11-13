import { useCallback, useEffect, useRef, useState } from "react"
import { toast } from "sonner"
import { KeyRound, LineChart, Sparkles, Wallet } from "lucide-react"

import { LogPanel } from "@/components/LogPanel"
import { MarketTable } from "@/components/MarketTable"
import { ModelTable } from "@/components/ModelTable"
import { ParamsPanel } from "@/components/ParamsPanel"
import { PriceDialog } from "@/components/PriceDialog"
import { AccountsDialog } from "@/components/AccountsDialog"
import { StatsRow } from "@/components/StatsRow"
import { TopBar } from "@/components/TopBar"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Toaster } from "@/components/ui/sonner"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { api, withToken } from "@/lib/api"
import { applyTheme, getTheme, watchSystemTheme, type Theme } from "@/lib/theme"
import type {
  AccountInfo, Config, LogLine, MarketSnapshot, Row, Schema, Snapshot, Status,
} from "@/types"

export default function App() {
  const [status, setStatus] = useState<Status | null>(null)
  const [cfg, setCfg] = useState<Config | null>(null)
  const [orig, setOrig] = useState<Config | null>(null)
  const [schema, setSchema] = useState<Schema | null>(null)
  const [snap, setSnap] = useState<Snapshot | null>(null)
  const [market, setMarket] = useState<MarketSnapshot | null>(null)
  const [account, setAccount] = useState<AccountInfo | null>(null)
  const [view, setView] = useState<"mine" | "market">("market")
  const [marketLoading, setMarketLoading] = useState(false)
  const [logs, setLogs] = useState<LogLine[]>([])
  const [busy, setBusy] = useState(false)
  const [saving, setSaving] = useState(false)
  const [dirty, setDirty] = useState(false)
  const [picked, setPicked] = useState<Row | null>(null)
  const [accountsOpen, setAccountsOpen] = useState(false)
  const [confirmLive, setConfirmLive] = useState(false)
  const [theme, setTheme] = useState<Theme>(() => getTheme())
  const sseRef = useRef<EventSource | null>(null)
  const seqRef = useRef(0)
  const revRef = useRef(0)

  // ---- 主题 ----
  useEffect(() => {
    applyTheme(theme)
    return watchSystemTheme(() => applyTheme(getTheme()))
  }, [theme])

  const loadMarket = useCallback(async (force = false) => {
    setMarketLoading(true)
    try {
      setMarket(await api.market(force))
    } catch (e) {
      toast.error("行情拉取失败", { description: (e as Error).message })
    } finally {
      setMarketLoading(false)
    }
  }, [])

  const refreshStatus = useCallback(async () => {
    try {
      setStatus(await api.status())
    } catch {
      /* 后端可能还没起来 */
    }
  }, [])

  /** 状态 + 快照一起刷新（SSE 收到状态事件时用） */
  const refreshLive = useCallback(async (force = false) => {
    const [st, sn] = await Promise.allSettled([
      api.status(),
      // force=true 时跳过 304 短路：操作之后必须拿到"绝对最新"的一份
      api.snapshot(force ? undefined : revRef.current),
    ])
    if (st.status === "fulfilled") {
      setStatus(st.value)
      if (typeof st.value.rev === "number") {
        revRef.current = Math.max(revRef.current, st.value.rev)
      }
    }
    if (sn.status === "fulfilled" && sn.value) {
      setSnap(sn.value)
      if (typeof sn.value.rev === "number") revRef.current = sn.value.rev
    }
  }, [])

  const loadAll = useCallback(async () => {
    const [st, cf, sn, sc, lg] = await Promise.allSettled([
      api.status(),
      api.config(),
      api.snapshot(),
      api.schema(),
      fetch(withToken("/api/logs?since=0")).then((r) => r.json()),
    ])
    if (st.status === "fulfilled") {
      setStatus(st.value)
      if (st.value.hasKey) setView("mine")
    }
    if (cf.status === "fulfilled") {
      setCfg(cf.value)
      setOrig(cf.value)
      if (cf.value.has_key) void api.verify().then(setAccount).catch(() => setAccount(null))
    }
    if (sn.status === "fulfilled") setSnap(sn.value)
    if (sc.status === "fulfilled") setSchema(sc.value)
    if (lg.status === "fulfilled" && lg.value?.lines) {
      setLogs((prev) => (prev.length ? prev : lg.value.lines))
    }
  }, [])

  useEffect(() => {
    void loadAll()
    // 状态靠 SSE 推送；这里兜底：漏事件、页面被挂起后恢复、SSE 断线期间。
    // 自动运行开着的时候刷新要更勤（否则改完价要等半分钟才看见）。
    // 每 2 秒问一次 status（几百字节）；rev 一变就拉整份快照 ——
    // 不管 SSE 有没有被代理挡住，界面最多 2 秒就同步（这是"操作完立刻能看到"的兜底）
    const t = setInterval(async () => {
      try {
        const st = await api.status()
        setStatus(st)
        if (typeof st.rev === "number" && st.rev !== revRef.current) {
          revRef.current = st.rev
          await refreshLive(true)
        }
      } catch {
        /* 后端可能正在重启 */
      }
    }, 2000)
    const onWake = () => {
      if (document.visibilityState === "visible") void refreshLive(true)
    }
    window.addEventListener("focus", onWake)
    document.addEventListener("visibilitychange", onWake)
    return () => {
      clearInterval(t)
      window.removeEventListener("focus", onWake)
      document.removeEventListener("visibilitychange", onWake)
    }
  }, [loadAll, refreshLive])

  useEffect(() => {
    void loadMarket(false)
  }, [loadMarket])

  // 停在「全市场行情」页时定时问一次（后端 stale-while-revalidate，自己决定要不要真刷新）
  useEffect(() => {
    if (view !== "market") return
    const t = setInterval(() => void loadMarket(false), 30000)
    return () => clearInterval(t)
  }, [view, loadMarket])

  // 后端在后台刷新行情时自动再来问一次
  useEffect(() => {
    if (!market) return
    const pending = market.refreshing || (market.rows.length === 0 && !market.error)
    if (!pending) return
    const t = setTimeout(() => void loadMarket(false), 2500)
    return () => clearTimeout(t)
  }, [market, loadMarket])

  // SSE：日志 + 状态事件（rev 变了就立刻刷新状态与快照）
  useEffect(() => {
    let es: EventSource | null = null
    let timer: number | undefined
    let closed = false

    const connect = () => {
      const es2 = new EventSource(
        withToken(`/api/events?since=${seqRef.current}&rev=${revRef.current}`)
      )
      es = es2
      sseRef.current = es2
      es2.onmessage = (ev) => {
        let data: { seq?: number; rev?: number; lines?: LogLine[] }
        try {
          data = JSON.parse(ev.data)
        } catch {
          return
        }
        if (typeof data.seq === "number") {
          seqRef.current = Math.max(seqRef.current, data.seq)
        }
        if (data.lines?.length) {
          setLogs((prev) => {
            const seen = new Set(prev.map((l) => l.seq))
            const add = data.lines!.filter((l) => !seen.has(l.seq))
            return add.length ? [...prev, ...add].slice(-600) : prev
          })
        }
        if (typeof data.rev === "number" && data.rev !== revRef.current) {
          revRef.current = data.rev
          void refreshLive(true)
        }
      }
      // 不用浏览器自带重连（它会把 since/rev 丢掉）：自己带游标重连
      es2.onerror = () => {
        es2.close()
        if (es === es2) es = null
        if (closed) return
        timer = window.setTimeout(connect, 1500)
      }
    }

    connect()
    return () => {
      closed = true
      if (timer) window.clearTimeout(timer)
      es?.close()
      sseRef.current = null
    }
  }, [refreshLive])

  // 一轮正在跑（手动或自动）时高频刷新：改价落地后界面几百毫秒内就能看到
  const running = !!(busy || status?.running || status?.job === "running")
  useEffect(() => {
    if (!running) return
    const t = setInterval(() => void refreshLive(true), 1500)
    return () => clearInterval(t)
  }, [running, refreshLive])

  const runCycle = useCallback(
    async (opts: { live?: boolean } = {}) => {
      setBusy(true)
      const t = toast.loading("正在跑一轮…", { description: "抓取市场报价并计算决策" })
      try {
        await api.run({ live: opts.live ?? !cfg?.dry_run })
        // 一轮可能十几秒到几十秒：轮询 job 状态，避免请求超时
        const deadline = Date.now() + 240000
        let job = await api.job()
        while (job.state === "running" && Date.now() < deadline) {
          await new Promise((r) => setTimeout(r, 1200))
          job = await api.job()
        }
        if (job.state === "error") {
          toast.error("运行失败", { description: job.error || "未知错误", id: t })
          return
        }
        if (job.state === "running") {
          toast.warning("运行超时", { description: "任务仍在后台执行，稍后刷新即可", id: t })
          return
        }
        const out = await api.snapshot()
        setSnap(out)
        const s = out.summary
        const real = out.mode === "live"
        if (real && (s?.examined ?? 0) === 0) {
          toast.warning("没有找到可管理的模型", {
            id: t,
            description: "确认这把 key 属于 publisher 账号、已在 dashboard 上架过模型，或检查 only_models 白名单",
          })
          return
        }
        toast.success(
          real
            ? `已执行：检查 ${s?.examined} 个模型，改价 ${s?.changed} 个${s?.verified ? `，回读校验 ${s.verified} 个通过` : ""}`
            : `演练完成：${s?.would_change} 个模型需要调整`,
          {
            id: t,
            description: `API 调用 ${s?.calls} 次 · 耗时 ${s?.duration}s${
              real ? "" : " · 未下发任何改动"
            }${s?.mismatch ? ` · ⚠ ${s.mismatch} 个回读不一致` : ""}`,
          }
        )
        await refreshLive(true)          // 写完/回读校验后的最终快照，别再让用户手动刷新
      } catch (e) {
        toast.error("运行失败", { description: (e as Error).message, id: t })
      } finally {
        setBusy(false)
      }
    },
    [cfg?.dry_run, refreshLive]
  )

  const patch = useCallback((p: Partial<Config>) => {
    setCfg((c) => (c ? { ...c, ...p } : c))
    setDirty(true)
  }, [])

  const saveCfg = useCallback(
    async (p?: Partial<Config>) => {
      if (!cfg) return
      setSaving(true)
      try {
        const res = await api.saveConfig(p ?? cfg)
        setCfg(res.config)
        setOrig(res.config)
        setDirty(false)
        toast.success("参数已保存", { description: "下一轮决策即生效" })
        if (res.config.has_key) {
          try {
            const acc = await api.verify()
            setAccount(acc)
            toast.success("API key 有效", {
              description: `${acc.email ?? ""} ${acc.roles?.join("/") ?? ""}`,
            })
            setView("mine")
          } catch (e) {
            setAccount(null)
            toast.error("API key 校验失败", { description: (e as Error).message })
          }
        }
        void refreshStatus()
      } catch (e) {
        toast.error("保存失败", { description: (e as Error).message })
      } finally {
        setSaving(false)
      }
    },
    [cfg, refreshStatus]
  )

  const toggleMode = useCallback(
    async (live: boolean) => {
      if (live) {
        setConfirmLive(true)
        return
      }
      await saveCfg({ dry_run: true } as Partial<Config>)
      toast.info("已切换回 DRY-RUN（演练模式）")
    },
    [saveCfg]
  )

  const calibrate = useCallback(async () => {
    const t = toast.loading("正在量「我在每个模型到底挂出了几家」…（约 1~2 分钟，期间价格会临时高 2pp，随后自动还原）")
    try {
      const out = await api.calibrate({ live: true })
      if (!out.ok) throw new Error(out.error || "校准失败")
      toast.success(`校准完成：${out.agreed ?? ""} 个模型三条等式一致`, {
        id: t,
        description: `已还原 ${out.restored ?? ""}`,
      })
      setSnap(await api.snapshot())
    } catch (e) {
      toast.error("校准失败", { description: (e as Error).message, id: t })
    }
  }, [])

  /** 单模型最高出价：批量设置 / 清除（空数组 = 一键清掉全部，回落全局值） */
  const clearHalt = useCallback(
    async (models: string[]) => {
      try {
        const out = await api.clearHalt(models)
        toast.success(
          out.freed ? `已解除 ${out.freed} 个模型的停手` : "没有需要解除的停手",
          { description: out.freed ? "下一轮就会自动恢复改价" : undefined }
        )
      } catch (e) {
        toast.error("解除失败", { description: (e as Error).message })
      }
      await refreshLive(true)
    },
    [refreshLive]
  )

  const setSell = useCallback(
    async (models: string[], enabled: boolean, minutes?: number) => {
      try {
        const out = await api.setSell(models, enabled, minutes)
        const n = out.done.length
        toast.success(
          enabled
            ? `已恢复 ${n} 个模型的竞价`
            : n
              ? `已停售 ${n} 个模型`
              : "没有需要变更的模型",
          {
            description: enabled
              ? "下一轮会按当前市场重新定价"
              : minutes === 0
                ? "选的是「一直停」：点「恢复」才重新开卖"
                : "到点或市场价回升后会自动恢复竞价",
          }
        )
        if (out.failed?.length) {
          toast.error(`${out.failed.length} 个没成功`, {
            description: out.failed.slice(0, 3).join("、"),
          })
        }
      } catch (e) {
        toast.error("停售/恢复失败", { description: (e as Error).message })
      }
      await refreshLive(true)
    },
    [refreshLive]
  )

  const applyCaps = useCallback(
    async (table: Record<string, number>, msg: string) => {
      if (!cfg) return
      try {
        const res = await api.saveConfig({ ...cfg, model_max_pct_off: table })
        setCfg(res.config)
        setOrig(res.config)
        setDirty(false)
        toast.success(msg, {
          description:
            Object.keys(table).length === 0
              ? `全部回落到全局上限 ${res.config.max_pct_off}%`
              : `下一轮决策即生效`,
        })
      } catch (e) {
        toast.error("保存失败", { description: (e as Error).message })
      }
    },
    [cfg]
  )

  const setCaps = useCallback(
    async (models: string[], value: number) => {
      const table = { ...((cfg?.model_max_pct_off as Record<string, number>) || {}) }
      for (const m of models) table[m] = value
      await applyCaps(table, `${models.length} 个模型的最高出价已设为 ${value}%`)
    },
    [cfg, applyCaps]
  )

  const clearCaps = useCallback(
    async (models: string[]) => {
      const table = { ...((cfg?.model_max_pct_off as Record<string, number>) || {}) }
      if (models.length === 0) {
        for (const k of Object.keys(table)) delete table[k]
        await applyCaps(table, "已清除全部独立上限")
        return
      }
      for (const m of models) delete table[m]
      await applyCaps(table, `已清除 ${models.length} 个模型的独立上限`)
    },
    [cfg, applyCaps]
  )

  const toggleAuto = useCallback(async (v: boolean) => {
    try {
      setStatus(await api.setAuto(v))
      toast[v ? "success" : "info"](v ? "自动轮询已开启" : "自动轮询已暂停")
    } catch (e) {
      toast.error("切换失败", { description: (e as Error).message })
    }
  }, [])

  const submitAsk = useCallback(
    async (pctOff: number, force: boolean) => {
      if (!picked) return
      try {
        const out = await api.ask({ slug: picked.slug, uuid: picked.uuid, pctOff, force })
        if (out.applied) toast.success(`${picked.model} 已设为折扣 ${out.pctOff}%`)
        else toast.info("已模拟（dry-run 未下发）", { description: "切到「实盘」或勾选强制下发才会真正改价" })
        setSnap(await api.snapshot())
      } catch (e) {
        toast.error("改价失败", { description: (e as Error).message })
      }
    },
    [picked]
  )

  return (
    <div className="min-h-screen">
      <TopBar
        status={status}
        busy={busy || !!status?.running}
        theme={theme}
        onThemeChange={setTheme}
        onRun={() => void runCycle()}
        onRefresh={() => void runCycle({ live: false })}
        onToggleAuto={(v) => void toggleAuto(v)}
        onToggleMode={(live) => void toggleMode(live)}
      />

      <main className="mx-auto max-w-[1600px] space-y-4 px-4 py-4">
        {status && !status.hasKey && (
          <Card className="border-primary/30 bg-primary/[0.06]">
            <CardContent className="flex flex-wrap items-center gap-3 p-4">
              <KeyRound className="h-5 w-5 text-primary" />
              <div className="min-w-[280px] flex-1">
                <div className="text-sm font-medium">当前显示的是真实公开行情（不需要 key）</div>
                <p className="text-xs text-muted-foreground">
                  要看到<b>你自己的挂单</b>、拿到<b>完整决策</b>并<b>真实改价</b>，需要一把 config 类型的 key：
                  dashboard → API Keys → 新建 → kind 选 <b>config</b>（可读价、可改价；不能花钱、不能提现）。
                  粘贴到右侧「参数 → API Key」，会自动校验并切到你的账户视图。
                </p>
              </div>
              <Button size="sm" variant="secondary" onClick={() => void loadMarket(true)}>
                刷新公开行情
              </Button>
            </CardContent>
          </Card>
        )}

        {account && (
          <Card className="border-success/30 bg-success/[0.05]">
            <CardContent className="flex flex-wrap items-center gap-3 p-3 text-xs">
              <Wallet className="h-4 w-4 text-success" />
              <span className="font-medium">已连接：{account.email ?? account.id}</span>
              <Badge variant="secondary">{account.status ?? "active"}</Badge>
              {(account.roles ?? []).map((r) => (
                <Badge key={r} variant="outline">{r}</Badge>
              ))}
              {account.balances && Object.keys(account.balances).length > 0 && (
                <span className="text-muted-foreground">
                  {Object.entries(account.balances).map(([k, v]) => `${k}: ${v}`).join(" · ")}
                </span>
              )}
            </CardContent>
          </Card>
        )}

        <StatsRow status={status} snap={snap} market={market} view={view} />

        <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_380px]">
          <div className="space-y-4">
            <div className="flex items-center justify-between">
              <Tabs value={view} onValueChange={(v) => setView(v as "mine" | "market")}>
                <TabsList>
                  <TabsTrigger value="mine" className="gap-1.5 text-xs">
                    <Wallet className="h-3.5 w-3.5" /> 我的挂单 &amp; 决策
                  </TabsTrigger>
                  <TabsTrigger value="market" className="gap-1.5 text-xs">
                    <LineChart className="h-3.5 w-3.5" /> 全市场行情
                  </TabsTrigger>
                </TabsList>
              </Tabs>
              <div className="flex items-center gap-2">
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => setAccountsOpen(true)}
                  disabled={!status?.hasKey}
                  title="新增/删除/启停账号；账号更新后要点里面的「重新检查账号」才会生效"
                >
                  账号管理
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => void calibrate()}
                  disabled={busy || !status?.hasKey}
                  title="短暂把价格抬高 2pp 量一次「我在每个模型到底挂出了几家」，随后自动还原"
                >
                  校准有效挂出
                </Button>
                {view === "mine" && !status?.hasKey && (
                  <span className="text-[11px] text-muted-foreground">需要先配置 API key</span>
                )}
              </div>
            </div>

            {view === "mine" ? (
              <ModelTable
                snap={snap}
                busy={busy}
                dryRun={!!cfg?.dry_run}
                onRun={() => void runCycle()}
                onPick={setPicked}
                modelCaps={(cfg?.model_max_pct_off as Record<string, number>) || {}}
                onSetCaps={setCaps}
                onClearCaps={clearCaps}
        onClearHalt={clearHalt}
        onSetSell={setSell}
        sellJob={status?.sell}
              />
            ) : (
              <MarketTable market={market} loading={marketLoading} onRefresh={(f) => void loadMarket(f)} />
            )}
            <LogPanel logs={logs} onClear={() => setLogs([])} />
          </div>

          <div className="xl:sticky xl:top-[68px] xl:max-h-[calc(100vh-84px)]">
            <ParamsPanel
              cfg={cfg}
              schema={schema}
              dirty={dirty}
              saving={saving}
              onChange={patch}
              onSave={() => void saveCfg()}
              onReset={() => {
                setCfg(orig)
                setDirty(false)
              }}
              onSetKey={(k) => void saveCfg({ api_key: k } as Partial<Config>)}
            />
          </div>
        </div>

        <footer className="flex items-center justify-center gap-2 pb-6 pt-2 text-center text-[11px] text-muted-foreground">
          <Sparkles className="h-3 w-3 shrink-0" />
          报价旋钮只有 pctOff（相对官方价的折扣，数值越大越便宜）；挂单价 = 官方价 × (1 − pctOff/100)
        </footer>
      </main>

      <PriceDialog
        row={picked}
        dryRun={!!cfg?.dry_run}
        onClose={() => setPicked(null)}
        onSubmit={submitAsk}
        maxPctOff={
          (cfg?.model_max_pct_off as Record<string, number> | undefined)?.[picked?.model ?? ""] ??
          cfg?.max_pct_off
        }
        grid={schema?.grid}
        maxSource={picked?.maxPctOffSource ?? "global"}
        globalMax={cfg?.max_pct_off}
        onSaveMax={async (model, value) => {
          const table = { ...((cfg?.model_max_pct_off as Record<string, number>) || {}), [model]: value }
          await saveCfg({ model_max_pct_off: table } as Partial<Config>)
          toast.success(`${model} 的最高出价已设为 ${value}%`)
        }}
        onClearMax={async (model) => {
          const table = { ...((cfg?.model_max_pct_off as Record<string, number>) || {}) }
          delete table[model]
          await saveCfg({ model_max_pct_off: table } as Partial<Config>)
          toast.success(`${model} 已回落到全局上限 ${cfg?.max_pct_off ?? "—"}%`)
        }}
      />

      <AccountsDialog
        open={accountsOpen}
        onOpenChange={setAccountsOpen}
        slug={snap?.upstreams?.[0]}
      />

      <Dialog open={confirmLive} onOpenChange={setConfirmLive}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>切换到实盘（LIVE）？</DialogTitle>
            <DialogDescription>
              之后的每一轮都会<b>真实修改你在 InferHub 上的挂单折扣</b>（pctOff），并按平台规则换算成实际成交价。
              正在进行的会话会在空闲 5 分钟（最多 30 分钟）后按新价计费。
            </DialogDescription>
          </DialogHeader>
          <div className="rounded-lg border bg-muted/40 p-3 text-xs text-muted-foreground">
            建议确认：① 折扣上限 <b>max_pct_off</b> 与底价已设好；② 用 only_models 白名单先小范围试；
            ③ 已跑过至少一轮演练并核对了目标折扣。
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirmLive(false)}>
              再想想
            </Button>
            <Button
              variant="destructive"
              onClick={async () => {
                setConfirmLive(false)
                await saveCfg({ dry_run: false } as Partial<Config>)
                toast.warning("已切换到实盘：下一轮将真实改价")
              }}
            >
              我确认，切换到实盘
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Toaster theme={theme} />
    </div>
  )
}
