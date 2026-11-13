import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { toast } from "sonner"

import { AccountsDialog } from "@/components/AccountsDialog"
import { DeskTable } from "@/components/DeskTable"
import { Inspector } from "@/components/Inspector"
import { LogStream } from "@/components/LogStream"
import { MarketBook } from "@/components/MarketBook"
import { RangeDialog } from "@/components/RangeDialog"
import { SettingsPanel } from "@/components/SettingsPanel"
import { StatusRail, type View } from "@/components/StatusRail"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Toaster } from "@/components/ui/sonner"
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
  const [view, setView] = useState<View>("desk")
  const [marketLoading, setMarketLoading] = useState(false)
  const [logs, setLogs] = useState<LogLine[]>([])
  const [busy, setBusy] = useState(false)
  const [saving, setSaving] = useState(false)
  const [dirty, setDirty] = useState(false)
  const [pickedModel, setPickedModel] = useState<string | null>(null)
  const [priceRow, setPriceRow] = useState<Row | null>(null)
  const [accountsOpen, setAccountsOpen] = useState(false)
  const [confirmLive, setConfirmLive] = useState(false)
  const [theme, setTheme] = useState<Theme>(() => getTheme())
  const seqRef = useRef(0)
  const revRef = useRef(0)
  // 每秒走一次：状态条上的"快照有多旧"要自己会动，否则看起来像没刷新
  const [nowTs, setNowTs] = useState(() => Date.now())
  useEffect(() => {
    const t = setInterval(() => setNowTs(Date.now()), 1000)
    return () => clearInterval(t)
  }, [])

  // ---- 主题 ----
  useEffect(() => {
    applyTheme(theme)
    return watchSystemTheme(() => applyTheme(getTheme()))
  }, [theme])

  // 参数改了没保存就关页面 —— 提醒一句（否则改了一半就没了）
  useEffect(() => {
    if (!dirty) return
    const warn = (e: BeforeUnloadEvent) => {
      e.preventDefault()
      e.returnValue = ""
    }
    window.addEventListener("beforeunload", warn)
    return () => window.removeEventListener("beforeunload", warn)
  }, [dirty])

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
      if (typeof st.value.rev === "number") revRef.current = Math.max(revRef.current, st.value.rev)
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
    if (st.status === "fulfilled") setStatus(st.value)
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
    // 每 2 秒问一次 status（几百字节）；rev 一变就拉整份快照 ——
    // 不管 SSE 有没有被代理挡住，界面最多 2 秒就同步（"操作完立刻能看到"的兜底）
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

  // 停在「全市场」页时定时问一次（后端 stale-while-revalidate，自己决定要不要真刷新）
  useEffect(() => {
    if (view !== "book") return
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
      es2.onmessage = (ev) => {
        let data: { seq?: number; rev?: number; lines?: LogLine[] }
        try {
          data = JSON.parse(ev.data)
        } catch {
          return
        }
        if (typeof data.seq === "number") seqRef.current = Math.max(seqRef.current, data.seq)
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
    async (opts: { live?: boolean; readOnly?: boolean } = {}) => {
      setBusy(true)
      const t = toast.loading(opts.readOnly ? "正在读市场…" : "正在跑一轮…", {
        description: opts.readOnly
          ? "读 /market、/catalog 和各 upstream 的报价，重新算一遍决策（不写价）"
          : "抓取市场报价并计算决策",
      })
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
        const stamp = out.ts
          ? new Date(out.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false })
          : new Date().toLocaleTimeString("zh-CN", { hour12: false })
        toast.success(
          opts.readOnly
            ? `已读取市场：${s?.examined} 个模型，${s?.would_change ?? 0} 个要改价（没写）`
            : real
              ? `检查 ${s?.examined} 个模型，改价 ${s?.changed} 个${s?.verified ? `，回读校验 ${s.verified} 个通过` : ""}`
              : `演练完成：${s?.would_change} 个模型需要调整`,
          {
            id: t,
            description: `快照 ${stamp} · API 调用 ${s?.calls} 次 · 耗时 ${s?.duration}s${
              real ? "" : " · 未下发任何改动"
            }${s?.mismatch ? ` · ⚠ ${s.mismatch} 个回读不一致` : ""}`,
          }
        )
        await refreshLive(true)
        void loadMarket(true)          // 顺手把全市场行情也拉新（后台刷，不等）
      } catch (e) {
        toast.error("运行失败", { description: (e as Error).message, id: t })
      } finally {
        setBusy(false)
      }
    },
    [cfg, refreshLive, loadMarket]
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
      toast.info("已切回演练模式（不改价）")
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
          toast.error(`${out.failed.length} 个没成功`, { description: out.failed.slice(0, 3).join("、") })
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
            Object.keys(table).length === 0 ? `全部回落到全局 ${res.config.max_pct_off}%` : "下一轮决策即生效",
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
      await applyCaps(table, `${models.length} 个模型的最高折扣已设为 ${value}%`)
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
      if (!priceRow) return
      try {
        const out = await api.ask({ slug: priceRow.slug, uuid: priceRow.uuid, pctOff, force })
        if (out.applied) toast.success(`${priceRow.model} 已设为折扣 ${out.pctOff}%`)
        else toast.info("已模拟（演练模式未下发）", { description: "切到实盘或勾选强制下发才会真正改价" })
        setPriceRow(null)
        setSnap(await api.snapshot())
      } catch (e) {
        toast.error("改价失败", { description: (e as Error).message })
      }
    },
    [priceRow]
  )

  // 选中的行跟着快照走（每轮都在变，不能存整行）
  const selectedRow = useMemo(
    () => (snap?.rows ?? []).find((r) => r.model === pickedModel) ?? null,
    [snap, pickedModel]
  )
  const modelCaps = (cfg?.model_max_pct_off as Record<string, number>) || {}

  return (
    <div className="flex min-h-dvh flex-col xl:h-dvh xl:min-h-0 xl:overflow-hidden">
      <a
        href="#desk-main"
        className="sr-only focus:not-sr-only focus:absolute focus:left-2 focus:top-2 focus:z-50 focus:rounded-sm focus:bg-primary focus:px-2 focus:py-1 focus:text-[11px] focus:text-primary-foreground"
      >
        跳到主内容
      </a>
      <StatusRail
        status={status}
        snap={snap}
        busy={busy}
        theme={theme}
        view={view}
        onView={setView}
        onRun={() => void runCycle()}
        onToggleAuto={(v) => void toggleAuto(v)}
        onMode={(live) => void toggleMode(live)}
        onTheme={setTheme}
        onAccounts={() => setAccountsOpen(true)}
        onCalibrate={() => void calibrate()}
        onReadMarket={() => void runCycle({ live: false, readOnly: true })}
        lastUpdate={snap?.ts ?? null}
        nowAt={nowTs}
      />

      {/* 没有 key / 已连接：两条细带，不占地方 */}
      {status && !status.hasKey && (
        <div
          aria-live="polite"
          className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-border bg-primary/[0.06] px-3 py-1 text-[11px]"
        >
          <span className="font-medium">现在看到的是公开行情</span>
          <span className="text-muted-foreground">
            要看自己的挂单、拿到完整决策并真实改价，需要在「参数」里填一把 config 类型的 key
            （dashboard → API Keys → kind 选 config）。
          </span>
          <Button size="sm" variant="ghost" className="ml-auto h-6 px-2 text-[11px]" onClick={() => setView("settings")}>
            去填 key
          </Button>
        </div>
      )}
      {account && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-border px-3 py-1 text-[11px] text-muted-foreground">
          <span className="text-up">●</span>
          <span className="text-foreground">{account.email ?? account.id}</span>
          <span>{account.status ?? "active"}</span>
          {(account.roles ?? []).map((r) => (
            <span key={r} className="rounded-sm border border-border px-1 text-[10px]">{r}</span>
          ))}
          {account.balances && Object.keys(account.balances).length > 0 && (
            <span className="num">
              {Object.entries(account.balances).map(([k, v]) => `${k} ${v}`).join(" · ")}
            </span>
          )}
          <span className="num ml-auto">{status?.keyMasked}</span>
        </div>
      )}

      <div className="flex min-h-0 flex-1 xl:flex-row">
        <main id="desk-main" className="flex min-h-0 min-w-0 flex-1 flex-col">
          {view === "desk" && (
            <>
              <DeskTable
                snap={snap}
                busy={busy}
                dryRun={!!cfg?.dry_run}
                selected={pickedModel}
                onSelect={(r) => setPickedModel(r.model)}
                modelCaps={modelCaps}
                onOpenPrice={setPriceRow}
                onSetCaps={setCaps}
                onClearCaps={clearCaps}
                onClearHalt={clearHalt}
                onSetSell={setSell}
                sellJob={status?.sell}
              />
              <div className="max-h-[60dvh] overflow-y-auto border-t border-border xl:hidden">
                <Inspector
                  row={selectedRow}
                  busy={busy}
                  modelCaps={modelCaps}
                  globalMax={cfg?.max_pct_off}
                  onOpenPrice={setPriceRow}
                  onSetSell={setSell}
                  onClearHalt={clearHalt}
                  onClearCap={clearCaps}
                />
              </div>
            </>
          )}
          {view === "book" && (
            <MarketBook market={market} loading={marketLoading} onRefresh={(f) => void loadMarket(f)} />
          )}
          {view === "settings" && (
            <SettingsPanel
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
          )}
          <LogStream logs={logs} onClear={() => setLogs([])} />
        </main>

        {view === "desk" && (
          <div className="hidden min-h-0 xl:flex">
            <Inspector
              row={selectedRow}
              busy={busy}
              modelCaps={modelCaps}
              globalMax={cfg?.max_pct_off}
              onOpenPrice={setPriceRow}
              onSetSell={setSell}
              onClearHalt={clearHalt}
              onClearCap={clearCaps}
            />
          </div>
        )}
      </div>

      <RangeDialog
        key={priceRow?.model ?? "closed"}
        row={priceRow}
        dryRun={!!cfg?.dry_run}
        grid={schema?.grid}
        maxPctOff={modelCaps[priceRow?.model ?? ""] ?? cfg?.max_pct_off}
        maxSource={priceRow?.maxPctOffSource ?? "global"}
        globalMax={cfg?.max_pct_off}
        onClose={() => setPriceRow(null)}
        onSubmit={submitAsk}
        onSaveMax={async (model, value) => {
          await setCaps([model], value)
          toast.success(`${model} 的最高折扣已设为 ${value}%`)
        }}
        onClearMax={async (model) => {
          await clearCaps([model])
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
            <DialogTitle>切到实盘（LIVE）？</DialogTitle>
            <DialogDescription className="text-[12px]">
              之后的每一轮都会<b>真实修改你在 InferHub 上的挂单折扣</b>（pctOff），
              并按平台规则换算成实际成交价。正在进行的会话会在空闲 5 分钟（最多 30 分钟）后按新价计费。
            </DialogDescription>
          </DialogHeader>
          <div className="rounded-sm border border-border bg-muted/40 p-2.5 text-[11px] text-muted-foreground">
            建议先确认：① 最高折扣与绝对底价已设好；② 想小范围试就先在 only_models 里填白名单；
            ③ 已经跑过一轮演练并核对了目标折扣。
          </div>
          <DialogFooter>
            <Button variant="ghost" size="sm" onClick={() => setConfirmLive(false)}>
              再想想
            </Button>
            <Button
              size="sm"
              onClick={async () => {
                setConfirmLive(false)
                await saveCfg({ dry_run: false } as Partial<Config>)
                toast.warning("已切到实盘：下一轮将真实改价")
              }}
            >
              确认切到实盘
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Toaster theme={theme} />
    </div>
  )
}
