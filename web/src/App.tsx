import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Loader2, RefreshCw } from "lucide-react"
import { toast } from "sonner"

import { AccountBreakdown } from "@/components/AccountBreakdown"
import { AccountsDialog } from "@/components/AccountsDialog"
import { DeskTable } from "@/components/DeskTable"
import { Inspector } from "@/components/Inspector"
import { LogStream } from "@/components/LogStream"
import { MarketBook } from "@/components/MarketBook"
import { PoolBar } from "@/components/PoolBar"
import { DiscountRangeDialog } from "@/components/DiscountRangeDialog"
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
import { cn, fmtUsd, logMatchesPlatform, timeAgo } from "@/lib/utils"
import { Analysis } from "@/pages/Analysis"
import type {
  AccountInfo, Config, LogLine, MarketSnapshot, Row, Schema, Snapshot, Status,
} from "@/types"

/**
 * 只挑出**真的改过**的键。
 *
 * 为什么不能把整份配置发回去：AI 开关、折扣范围、每个平台的卖法都由**别的入口**
 * 直接写配置，浏览器里的这份不一定是最新的；整份回写会把它们悄悄覆盖掉。
 * 线上真事（2026-12-01）：AI 开着，去参数页点了一次「保存」—— 浏览器里那份
 * `ai_enabled` 还是旧的 false，于是保存把 AI 关掉了，界面上也不会有任何提示。
 */
function changedCfg(before: Partial<Config> | null, after: Partial<Config> | null): Partial<Config> {
  const out: Partial<Config> = {}
  if (!after) return out
  if (!before) return { ...after }
  for (const key of Object.keys(after) as (keyof Config)[]) {
    if (JSON.stringify(before[key]) !== JSON.stringify(after[key])) out[key] = after[key]
  }
  return out
}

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
  const [rangeModels, setRangeModels] = useState<string[] | null>(null)
  const [accountsOpen, setAccountsOpen] = useState(false)
  /** 「每个账户」明细（状态条上的余额 / 账号 / 积分 / 周期收入都是它的合计） */
  const [breakdownOpen, setBreakdownOpen] = useState(false)
  const [confirmLive, setConfirmLive] = useState(false)
  /**
   * 当前只看哪个平台（"" = 全部）。
   *
   * 我是多平台账号（codebuddy-cn 156 个号、opencode-go 1 个）：两个平台的对手簿、
   * 账号池、卖法都各算各的，混在一张表里既看不清也会让人以为"我的数量"是两边之和。
   * 选中的平台记在 localStorage，刷新页面还在。
   */
  const [platform, setPlatform] = useState<string>(() => localStorage.getItem("ih_platform") ?? "")
  const [theme, setTheme] = useState<Theme>(() => getTheme())
  const seqRef = useRef(0)
  const revRef = useRef(0)
  // 每秒走一次：状态条上的"快照有多旧"要自己会动，否则看起来像没刷新
  const [nowTs, setNowTs] = useState(() => Date.now())
  /** 上一次把"我的那一半"（账号 / 余额 / 收入）拉下来的时刻 */
  const [selfAt, setSelfAt] = useState<number | null>(null)
  /** 渲染期的 dirty 镜像：refreshSelf 里要判断"用户是不是正在编辑参数" */
  const dirtyRef = useRef(false)
  /** 上次拉"我这一半"的时刻（节流用：别每次快照变动都去打 /me） */
  const selfAtRef = useRef(Date.now())
  useEffect(() => {
    const t = setInterval(() => setNowTs(Date.now()), 1000)
    return () => clearInterval(t)
  }, [])

  // ---- 主题 ----
  useEffect(() => {
    applyTheme(theme)
    return watchSystemTheme(() => applyTheme(getTheme()))
  }, [theme])

  useEffect(() => {
    dirtyRef.current = dirty
  }, [dirty])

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

  /**
   * "我的那一半"：账号（含余额 / 收入 / 待结）、参数、状态。
   *
   * 这一份东西不在 2 秒轮询里 —— 每次轮询都去打 /me 会白白吃掉限流额度。
   * 所以它只在打开页面、以及按「刷新」时拉一次；拉完记一个时间戳，界面上能看见"刚刷过"。
   */
  const refreshSelf = useCallback(async (): Promise<AccountInfo | null> => {
    const [st, cf, acc] = await Promise.allSettled([api.status(), api.config(), api.verify()])
    if (st.status === "fulfilled") setStatus(st.value)
    // 有未保存的参数改动时不要用服务端的旧值盖掉用户正在编辑的东西
    if (cf.status === "fulfilled" && !dirtyRef.current) {
      setCfg(cf.value)
      setOrig(cf.value)
    }
    const info = acc.status === "fulfilled" ? acc.value : null
    setAccount(info)
    selfAtRef.current = Date.now()
    setSelfAt(selfAtRef.current)
    return info
  }, [])

  /**
   * 只刷"钱"：余额 / 收益 / 我的报价 + **重算收入速率**（按钮在状态条「收入」旁边）。
   *
   * `/api/mine` 会把这次的余额读数交给 `income.advance()`（滑动窗口），所以点完这个
   * 按钮，状态条上的「收入 $x/时」和「钱包」用的是**同一次读数**算出来的，不会出现
   * "钱包动了、平均收入不动"。不跑市场、不改价。
   */
  /**
   * 清除失效账号：**每个有失效账号的平台各清一次**（我是多平台账号，
   * 以前只清第一个 upstream —— codebuddy-cn 的清了，opencode-go 的没动）。
   * 删完服务端会立刻重读账号池，这里再刷一次状态就好。
   */
  const [poolBusy, setPoolBusy] = useState(false)
  const clearInvalid = useCallback(async () => {
    const all = status?.accounts?.upstreams ?? []
    // 选了哪个平台就只清那个平台；「全部」= 每个有失效账号的平台各清一次
    const scoped = platform ? all.filter((u) => u.slug === platform) : all
    const ups = scoped.filter((u) => (u.invalid ?? 0) > 0)
    const slugs = ups.length
      ? ups.map((u) => u.slug)
      : (platform ? scoped : all).map((u) => u.slug)
    if (!slugs.length) {
      toast.error("还没有读到账号池，稍等几秒再点")
      return
    }
    setPoolBusy(true)
    try {
      let deleted = 0
      for (const slug of slugs) {
        const out = await api.accountDeleteInvalid(slug)
        deleted += out.deleted ?? 0
      }
      toast.success(`已清除失效账号 ${deleted} 个`, {
        description: slugs.length > 1 ? `清理了 ${slugs.length} 个平台` : "账号池数字已重新统计",
      })
      await refreshStatus()
    } catch (e) {
      toast.error("清除失效账号失败", { description: (e as Error).message })
    } finally {
      setPoolBusy(false)
    }
  }, [status?.accounts?.upstreams, platform, refreshStatus])

  const [incomeBusy, setIncomeBusy] = useState(false)
  const refreshIncome = useCallback(async () => {
    setIncomeBusy(true)
    try {
      const before = Number(account?.balances?.publisher_earnings ?? NaN)
      // 一次读"我自己的数据"：余额 + 我的报价 + **收入速率**（同一个读数推进，
      // 所以刷新收入之后状态条上的速率也立刻跟着变，不用等下一轮）
      const mine = await api.mine()
      const [a, st] = await Promise.allSettled([api.verify(), api.status()])
      if (st.status === "fulfilled") setStatus(st.value)
      const info = a.status === "fulfilled" ? a.value : null
      if (info) {
        setAccount(info)
        selfAtRef.current = Date.now()
        setSelfAt(selfAtRef.current)
      }
      const now = Number(
        info?.balances?.publisher_earnings ??
          mine.balances?.publisherEarningsUsdc ??
          mine.income?.total ??
          NaN
      )
      const diff = Number.isFinite(before) && Number.isFinite(now) ? now - before : null
      const rate = mine.income?.perSecond
      const rateText =
        typeof rate === "number" ? ` · 约 $${fmtUsd(rate * 3600)}/时` : ""
      toast.success(`收入 $${fmtUsd(now)}${rateText}`, {
        description:
          diff === null
            ? "收入 / 待结 / 余额已更新"
            : diff > 0
              ? `比刚才多 $${fmtUsd(diff)}`
              : diff < 0
                ? `比刚才少 $${fmtUsd(Math.abs(diff))}`
                : "和刚才一样（这段时间没有新成交）",
      })
    } catch (e) {
      toast.error("收入刷新失败", { description: (e as Error).message })
    } finally {
      setIncomeBusy(false)
    }
  }, [account])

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
      if (cf.value.has_key) {
        void api
          .verify()
          .then((a) => {
            setAccount(a)
            selfAtRef.current = Date.now()
            setSelfAt(selfAtRef.current)
          })
          .catch(() => setAccount(null))
      }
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
    // 每 1 秒问一次 status（几百字节）；rev 一变就拉整份快照 ——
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
    }, 1000)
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

  // 「全市场」不后台轮询：那页不是实时要看的东西，点面板上的刷新按钮即可
  // （`loadMarket(true)`）。挂单与决策那两页才是要贴着市场的。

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

  // 服务端每跑完一轮（含自动轮）就会换一份快照 —— 顺手把余额/收入也带上，
  // 免得"收入"只有手动点刷新才动。30 秒最多一次，不浪费限流额度。
  useEffect(() => {
    if (!snap?.ts) return
    if (Date.now() - selfAtRef.current < 30_000) return
    void refreshSelf()
  }, [snap?.ts, refreshSelf])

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
      const t = toast.loading(opts.readOnly ? "正在刷新…" : "正在跑一轮…", {
        description: opts.readOnly
          ? "读一遍市场和我的挂单 / 账号 / 收入（不写价）"
          : "抓取市场报价并计算决策",
      })
      // 「刷新」要立刻看到我这一半（余额、收入、账号）—— 不等引擎那一轮跑完
      if (opts.readOnly) void refreshSelf()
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
        // 跑完再拉一次：收入、余额、账号状态可能在这几秒里就变了
        const me = opts.readOnly ? await refreshSelf() : null
        toast.success(
          opts.readOnly
            ? `已刷新：我的 ${s?.examined} 个挂单，${s?.would_change ?? 0} 个要改价（没写）`
            : real
              ? `检查 ${s?.examined} 个模型，改价 ${s?.changed} 个${s?.verified ? `，回读校验 ${s.verified} 个通过` : ""}`
              : `演练完成：${s?.would_change} 个模型需要调整`,
          {
            id: t,
            description: opts.readOnly
              ? `收入 $${fmtUsd(me?.balances?.publisher_earnings)}${
                  me?.balances?.payout_pending !== undefined
                    ? ` · 待结 $${fmtUsd(me.balances.payout_pending)}`
                    : ""
                }${me?.balances?.consumer_balance !== undefined
                  ? ` · 余额 $${fmtUsd(me.balances.consumer_balance)}`
                  : ""} · 快照 ${stamp}`
              : `快照 ${stamp} · API 调用 ${s?.calls} 次 · 耗时 ${s?.duration}s${
                  real ? "" : " · 未下发任何改动"
                }${s?.mismatch ? ` · ⚠ ${s.mismatch} 个回读不一致` : ""}`,
          }
        )
        await refreshLive(true)
        void loadMarket(true)          // 顺手把全市场行情也拉新（后台刷，不等）
        // 每跑完一轮，余额/收入也跟着走一遍（1 次请求，不用你手动点）
        if (!opts.readOnly) void refreshSelf()
      } catch (e) {
        toast.error("运行失败", { description: (e as Error).message, id: t })
      } finally {
        setBusy(false)
      }
    },
    [cfg, refreshLive, loadMarket, refreshSelf]
  )

  const patch = useCallback((p: Partial<Config>) => {
    setCfg((c) => (c ? { ...c, ...p } : c))
    setDirty(true)
  }, [])

  const saveCfg = useCallback(
    async (p?: Partial<Config>) => {
      if (!cfg) return
      // 整份保存只发改过的键（见 changedCfg 的说明）
      const body = p ?? changedCfg(orig, cfg)
      if (!p && Object.keys(body).length === 0) {
        setDirty(false)
        toast.info("参数没有改动")
        return
      }
      setSaving(true)
      try {
        const res = await api.saveConfig(body)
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
    [cfg, orig, refreshStatus]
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

  const clearHalt = useCallback(
    async (models: string[]) => {
      try {
        const out = await api.clearHalt(models)
        toast.success(
          out.freed ? `已解除 ${out.freed} 个模型的熔断` : "当前没有处于熔断的模型",
          {
            description: out.freed
              ? "下一轮就会自动恢复改价"
              : "防砸价 / 让价额度用完 / 价格异常 都不是熔断：它们是这一轮被拒绝，下一轮会自己重判",
          }
        )
      } catch (e) {
        toast.error("解除失败", { description: (e as Error).message })
      }
      await refreshLive(true)
    },
    [refreshLive]
  )

  const toggleAi = useCallback(async (v: boolean) => {
    try {
      await api.saveConfig({ ai_enabled: v })
      setStatus(await api.status())
      // 浏览器里的那份配置也要跟上：否则它一直带着旧的 ai_enabled，
      // 之后在参数页点一次「保存」就会把 AI 悄悄关掉（2026-12-01 线上）。
      // 用户正在编辑参数时不动它的草稿。
      if (!dirtyRef.current) {
        const cf = await api.config().catch(() => null)
        if (cf) {
          setCfg(cf)
          setOrig(cf)
        }
      }
      toast[v ? "success" : "info"](
        v ? "AI 已接管定价（卖法退成备用）" : "已关掉 AI：按卖法档位定价"
      )
    } catch (e) {
      toast.error("切换失败", { description: (e as Error).message })
    }
  }, [])

  const aiDecide = useCallback(
    async (models: string[]) => {
      try {
        const out = await api.aiDecide(models)
        toast.info(
          models.length ? `${models.length} 个模型已交给大模型` : `全部 ${out.models.length} 个模型已交给大模型`,
          { description: "出价后下一拍自动应用；大模型慢了会自动回落档位" }
        )
      } catch (e) {
        toast.error("立即决策失败", { description: (e as Error).message })
      }
    },
    []
  )

  const unlockManual = useCallback(
    async (models: string[]) => {
      try {
        const out = await api.manualUnlock(models)
        toast.success(
          out.freed ? `已解除 ${out.freed} 个模型的手动锁` : "当前没有处于手动锁的模型",
          { description: out.freed ? "下一轮就按档位重新定价" : "手动锁 15 分钟会自动过期" }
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
      const verb = enabled ? "恢复" : "停售"
      try {
        const out = await api.setSell(models, enabled, minutes)
        if (out.started === false) {
          toast.warning(out.error || "停售/恢复没有开始")
          await refreshLive(true)
          return
        }
        const done = Array.isArray(out.done) ? out.done.length : 0
        const total = typeof out.total === "number" ? out.total : done
        const running = out.job?.state === "running"
        const when = enabled
          ? "下一轮会按当前市场重新定价"
          : minutes === 0
            ? "选的是「一直停」：点「恢复」才重新开卖"
            : "到点或市场价回升后会自动恢复竞价"
        if (running && total > 0) {
          toast.success(`正在${verb} ${total} 个模型…`, { description: "表格上方有进度" })
        } else if (total > 0) {
          toast.success(`已${verb} ${total} 个模型`, { description: when })
        } else {
          toast.message(`没有需要${verb}的模型`, { description: "它们已经是这个状态了" })
        }
        if (Array.isArray(out.failed) && out.failed.length) {
          toast.error(`${out.failed.length} 个没成功`, {
            description: out.failed.slice(0, 3).join("、"),
          })
        }
      } catch (e) {
        toast.error(`${verb}失败`, { description: (e as Error).message })
      }
      await refreshLive(true)
    },
    [refreshLive]
  )

  const refreshCfg = useCallback(async () => {
    try {
      setCfg(await api.config())
    } catch {
      /* 配置刷新失败不影响已经生效的设置 */
    }
  }, [])

  const applyRange = useCallback(
    async (models: string[], p: { min: number | null; max: number | null }) => {
      try {
        await api.rangeSet({ models, min: p.min, max: p.max })
        await refreshCfg()
        const span = [p.min ?? "默认", p.max ?? "默认"].join(" ~ ")
        toast.success(`${models.length || "全部"} 个模型的折扣范围：${span}%`, {
          description: "下一轮决策即生效",
        })
      } catch (e) {
        toast.error("保存失败", { description: (e as Error).message })
      }
    },
    [refreshCfg]
  )

  const applyBand = useCallback(
    async (models: string[], delta: number) => {
      try {
        await api.rangeSet({ models, band: delta })
        await refreshCfg()
        toast.success(`${models.length || "全部"} 个模型：按当前价 ±${delta}%`, {
          description: "下一轮决策即生效",
        })
      } catch (e) {
        toast.error("保存失败", { description: (e as Error).message })
      }
    },
    [refreshCfg]
  )

  const clearRange = useCallback(
    async (models: string[]) => {
      try {
        const res = await api.rangeClear(models)
        await refreshCfg()
        toast.success(models.length ? `已清除 ${res.cleared} 条范围设置` : "已清除全部折扣范围")
      } catch (e) {
        toast.error("清除失败", { description: (e as Error).message })
      }
    },
    [refreshCfg]
  )

  const setCaps = useCallback(
    async (models: string[], value: number) => {
      await applyRange(models, { min: null, max: value })
    },
    [applyRange]
  )

  const clearCaps = useCallback(
    async (models: string[]) => {
      await clearRange(models)
    },
    [clearRange]
  )

  const toggleAuto = useCallback(async (v: boolean) => {
    try {
      setStatus(await api.setAuto(v))
      toast[v ? "success" : "info"](v ? "自动跑已开启" : "自动跑已暂停")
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

  // 单独设过范围（任一端口）的模型 —— 工具栏的「清除 N」按它算
  const modelCaps = useMemo(() => {
    const out: Record<string, number> = { ...((cfg?.model_max_pct_off as Record<string, number>) || {}) }
    for (const m of Object.keys((cfg?.model_min_pct_off as Record<string, number>) || {})) {
      if (out[m] === undefined) out[m] = Number(cfg?.max_pct_off ?? 99)
    }
    return out
  }, [cfg])

  // ---- 平台（upstream）：切换器 / 过滤 / 各自的卖法 ----
  const platforms = status?.upstreams ?? []
  const platformInfo = useMemo(
    () => platforms.find((p) => p.slug === platform) ?? null,
    [platforms, platform]
  )
  // 上次选的平台没了（账号撤了 / 换了机器）：回到「全部」，不要停在一个空表上
  useEffect(() => {
    if (!platform || !platforms.length) return
    if (!platforms.some((p) => p.slug === platform)) setPlatform("")
  }, [platform, platforms])
  useEffect(() => {
    if (platform) localStorage.setItem("ih_platform", platform)
    else localStorage.removeItem("ih_platform")
  }, [platform])

  /** 只看选中的平台：行、合计、账号栏、分析页都用这一份 */
  const rows = useMemo(
    () => (snap?.rows ?? []).filter((r) => !platform || r.slug === platform),
    [snap, platform]
  )
  const viewSnap = useMemo(() => {
    if (!snap) return null
    if (!platform) return snap
    const sum = snap.summary
    return {
      ...snap,
      rows,
      summary: sum
        ? {
            ...sum,
            examined: rows.length,
            changed: rows.filter((r) => r.written).length,
            would_change: rows.filter((r) => r.action === "set" && !r.written).length,
            holds: rows.filter((r) => r.action === "hold").length,
            skips: rows.filter((r) => r.action === "skip").length,
            dump_alerts: rows.filter((r) => r.dumping).length,
          }
        : sum,
    }
  }, [snap, rows, platform])

  /** 日志也跟着平台：只留这个平台的行（启动 / 成交流水这类全局行保留） */
  const visibleLogs = useMemo(() => {
    if (!platform) return logs
    const prefix = platformInfo?.prefix ?? ""
    const known = platforms.map((p) => p.prefix).filter(Boolean)
    return logs.filter((l) =>
      logMatchesPlatform(l as Record<string, unknown>, prefix, platform, known)
    )
  }, [logs, platform, platformInfo, platforms])

  // 选中的行跟着快照走（每轮都在变，不能存整行）
  const selectedRow = useMemo(
    () => rows.find((r) => r.model === pickedModel) ?? null,
    [rows, pickedModel]
  )

  /** 换卖法：选了平台 = 只改这个平台（另一个平台一动不动） */
  const setStrategy = useCallback(
    async (v: string) => {
      const opt = schema?.fields
        ?.find((f) => f.key === "strategy")
        ?.options?.find((o) => o.value === v)
      const name = opt?.label?.split(" —— ")[0] ?? v
      try {
        const out = await api.setStrategy(v, platform)
        const cf = await api.config().catch(() => null)
        if (cf) {
          setCfg(cf)
          setOrig(cf)
        }
        await refreshStatus()
        toast.success(
          `「${platform || "全部平台"}」卖法已切到「${name}」`,
          {
            description: out.unlocked
              ? `这个平台的 ${out.unlocked} 个手动价已解锁，下一拍按新档位对齐`
              : "下一拍按新档位对齐；另一个平台的价不动",
          }
        )
        await refreshLive(true)
      } catch (e) {
        toast.error("切换失败", { description: (e as Error).message })
      }
    },
    [platform, refreshStatus, refreshLive, schema]
  )
  /** 每个平台此刻的账号数 / 在售数（同一个平台的所有模型共用：挂单价是 upstream 级的） */
  const usableBySlug = useMemo(() => {
    const out: Record<string, { total: number; onsale: number; allModelsOn: boolean }> = {}
    for (const u of status?.accounts?.upstreams ?? []) {
      out[u.slug] = { total: u.total, onsale: u.onsale, allModelsOn: u.allModelsOn !== false }
    }
    return out
  }, [status])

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
        snap={viewSnap}
        busy={busy}
        theme={theme}
        view={view}
        onView={setView}
        onRun={() => void runCycle()}
        onToggleAuto={(v) => void toggleAuto(v)}
        onMode={(live) => void toggleMode(live)}
        onTheme={setTheme}
        onAccounts={() => setAccountsOpen(true)}
        onAccountsDetail={() => setBreakdownOpen(true)}
        strategy={platformInfo?.strategy ?? cfg?.strategy ?? "steady"}
        strategies={
          schema?.fields?.find((f) => f.key === "strategy")?.options?.map((o) => ({
            value: o.value,
            label: o.label,
          })) ?? []
        }
        onStrategy={(v) => void setStrategy(v)}
        ai={status?.ai}
        onToggleAi={(v) => void toggleAi(v)}
        platforms={platforms}
        platform={platform}
        onPlatform={setPlatform}
        onRefresh={() => void runCycle({ live: false, readOnly: true })}
        onRefreshIncome={() => void refreshIncome()}
        incomeBusy={incomeBusy}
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
          <PoolBar pool={status?.accounts} slug={platform}
                   busy={poolBusy} onClearInvalid={clearInvalid}
                   onDetail={() => setBreakdownOpen(true)} />
          {status?.accounts?.total ? (
            <span aria-hidden="true" className="h-3 w-px bg-border" />
          ) : null}
          <span className="text-up">●</span>
          <span className="text-foreground">{account.email ?? account.id}</span>
          <span>{account.status ?? "active"}</span>
          {(account.roles ?? []).map((r) => (
            <span key={r} className="rounded-sm border border-border px-1 text-[10px]">{r}</span>
          ))}
          {/* 金额（收益 / 余额 / 待结）只在状态条的「钱包」里显示一处；
              「刷新收入」按钮在「收入」旁边（状态条第二行）。这里只留身份与 key */}
          <span className="num ml-auto flex items-center gap-2">
            <span title={status?.keyCount && status.keyCount > 1
              ? `${status.keyCount} 个平台账号（主账号的 key 脱敏显示）`
              : "这把 key（脱敏）"}>
              {status?.keyMasked}
              {status?.keyCount && status.keyCount > 1 ? ` · ${status.keyCount} 个账号` : ""}
            </span>
          </span>
        </div>
      )}

      <div className="flex min-h-0 flex-1 xl:flex-row">
        <main id="desk-main" className="flex min-h-0 min-w-0 flex-1 flex-col">
          {view === "desk" && (
            <>
              <DeskTable
                key={platform || "all"}
                snap={viewSnap}
                busy={busy}
                dryRun={!!cfg?.dry_run}
                selected={pickedModel}
                onSelect={(r) => setPickedModel(r.model)}
                modelCaps={modelCaps}
                onOpenPrice={setPriceRow}
                onSetCaps={setCaps}
                onClearCaps={clearCaps}
                onOpenRange={setRangeModels}
                onClearHalt={clearHalt}
                onUnlockManual={unlockManual}
                onAiDecide={aiDecide}
                onSetSell={setSell}
                sellJob={status?.sell}
                ai={status?.ai}
                deskTs={status?.deskTs ?? null}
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
                  onUnlockManual={unlockManual}
                  onClearCap={clearCaps}
                  aiOn={!!status?.ai?.enabled}
                />
              </div>
            </>
          )}
          {view === "book" && (
            <MarketBook market={market} loading={marketLoading} onRefresh={(f) => void loadMarket(f)} />
          )}
          {view === "analysis" && <Analysis upstream={platform} />}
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
              onSetKey={(key, value) => void saveCfg({ [key]: value } as Partial<Config>)}
            />
          )}
          {/* 分析页不是操作台：日志（定价决策流水）放在这里只会挤掉图表和表格 */}
          {view !== "analysis" && (
            <LogStream
              logs={visibleLogs}
              scope={platformInfo?.slug ?? ""}
              onClear={() => setLogs([])}
            />
          )}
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
              onUnlockManual={unlockManual}
              onClearCap={clearCaps}
              lateAfter={Math.max(120, (status?.intervalSeconds ?? 300) * 1.5)}
              aiOn={!!status?.ai?.enabled}
              usable={selectedRow ? usableBySlug[selectedRow.slug] : undefined}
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
        minPctOff={cfg?.model_min_pct_off?.[priceRow?.model ?? ""]}
        globalMax={cfg?.max_pct_off}
        globalMin={cfg?.min_pct_off}
        onClose={() => setPriceRow(null)}
        onSubmit={submitAsk}
        onSaveRange={async (model, low, high) => {
          await applyRange([model], { min: low, max: high })
        }}
        onClearRange={async (model) => {
          await clearRange([model])
        }}
      />

      <DiscountRangeDialog
        open={rangeModels !== null}
        models={rangeModels ?? []}
        grid={schema?.grid ?? { min: 50, max: 99.9, tick: 0.1 }}
        rangeOf={(m) => {
          const r = rows.find((x) => x.model === m)
          return { min: r?.minPctOff ?? null, max: r?.maxPctOff ?? null }
        }}
        currentOf={(m) => rows.find((x) => x.model === m)?.myPctOff ?? null}
        onApply={applyRange}
        onBand={applyBand}
        onClear={clearRange}
        onClose={() => setRangeModels(null)}
      />

      <AccountsDialog
        open={accountsOpen}
        onOpenChange={setAccountsOpen}
        slug={platform}
        slugs={platforms.map((p) => p.slug)}
      />

      <AccountBreakdown
        open={breakdownOpen}
        onOpenChange={setBreakdownOpen}
        accounts={status?.perAccount}
        status={status}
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
