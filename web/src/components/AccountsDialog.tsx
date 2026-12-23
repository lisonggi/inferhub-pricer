import { useCallback, useEffect, useRef, useState } from "react"
import { toast } from "sonner"
import { api, type PoolMetric, type PoolSnapshot, type PoolTier, type ProviderAccount } from "@/lib/api"
import { fmtThawAt, fmtTokens } from "@/lib/utils"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Switch } from "@/components/ui/switch"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"

/**
 * 账号管理：增 / 删 / 查 / 改。
 *
 * 「重新检查账号」必须显式提供：账号 token / 额度更新后，平台侧不会自己重探，
 * 不 recheck 的话新额度永远不生效（界面会一直显示"没有可路由账号"）。
 */
export function AccountsDialog({
  open,
  onOpenChange,
  slug,
  slugs = [],
}: {
  open: boolean
  onOpenChange: (v: boolean) => void
  /** 只看这个平台（"" = 全部平台，表格里带平台列） */
  slug?: string
  /** 能加账号的平台（多平台时用它选"加到哪个平台"） */
  slugs?: string[]
}) {
  const [rows, setRows] = useState<ProviderAccount[]>([])
  const [busy, setBusy] = useState(false)
  const [keys, setKeys] = useState("")
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [pool, setPool] = useState<PoolSnapshot | null>(null)
  const [poolBusy, setPoolBusy] = useState(false)
  const [poolKeys, setPoolKeys] = useState("")
  const [poolTarget, setPoolTarget] = useState("1")
  const [poolMetric, setPoolMetric] = useState<PoolMetric>("used")
  const [poolPct, setPoolPct] = useState("0")
  const [poolTiers, setPoolTiers] = useState<
    Array<{ minLimit: string; maxLimit: string; metric: PoolMetric; pct: string }>
  >([])
  const poolSeeded = useRef("")
  /** 新增到哪个平台：选了平台就用它，否则用下拉框选 */
  const [target, setTarget] = useState(slug || slugs[0] || "")

  const slugKey = slugs.join(",")
  useEffect(() => {
    if (slug) {
      if (target !== slug) setTarget(slug)
      return
    }
    // 平台下线后 slugs 会变短：不能继续把旧的 target 发给后端（会加到已下线的平台）
    const next = slugs.includes(target) ? target : (slugs[0] || "")
    if (next !== target) setTarget(next)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug, slugKey, target])
  const addTo = slug || (slugs.includes(target) ? target : slugs[0] || "")

  const load = useCallback(async () => {
    try {
      const data = await api.accounts(slug || "")
      setRows(data.accounts)
    } catch (e) {
      toast.error("读取账号失败", { description: (e as Error).message })
    }
  }, [slug])

  const loadPool = useCallback(async () => {
    try {
      setPool(await api.pool())
    } catch {
      /* 备用池读不到不挡账号管理 */
    }
  }, [])

  useEffect(() => {
    if (open) {
      void load()
      void loadPool()
    }
  }, [open, load, loadPool])

  // 监控中的少量账号，额度/健康状态要能看到在变
  useEffect(() => {
    if (!open) return
    const timer = window.setInterval(() => void loadPool(), 5000)
    return () => window.clearInterval(timer)
  }, [open, loadPool])

  useEffect(() => {
    if (!addTo || poolSeeded.current === addTo || !pool) return
    const conf = pool.upstreams?.[addTo]
    // 只在切平台 / 第一次读到配置时初始化输入框；轮询返回同一份状态不能覆盖正在输入的值
    poolSeeded.current = addTo
    setPoolTarget(String(conf?.target ?? 1))
    setPoolMetric(conf?.metric === "remaining" ? "remaining" : "used")
    setPoolPct(String(conf?.pct ?? 0))
    setPoolTiers(
      (conf?.tiers ?? []).map((t) => ({
        minLimit: String(t.minLimit ?? 0),
        maxLimit: String(t.maxLimit ?? 0),
        metric: t.metric === "remaining" ? "remaining" : "used",
        pct: String(t.pct ?? 0),
      }))
    )
  }, [addTo, pool])

  useEffect(() => {
    poolSeeded.current = ""          // 切平台时重新读该平台的配置
  }, [addTo])

  const recheck = async () => {
    setBusy(true)
    const t = toast.loading("正在让平台重新检查账号…")
    try {
      const out = await api.recheck({ slug, target: "recoverable" })
      toast.success(`已重新检查 ${out.probed ?? 0} 个账号`, {
        id: t,
        description: out.error ? out.error : `${out.batches ?? 0} 批`,
      })
      await load()
    } catch (e) {
      toast.error("重新检查失败", { description: (e as Error).message, id: t })
    } finally {
      setBusy(false)
    }
  }

  const add = async () => {
    if (!keys.trim() || !addTo) return
    setBusy(true)
    try {
      const out = await api.accountAdd({ slug: addTo, keys })
      toast.success(`已加到 ${addTo}：新增 ${out.created} 个，失败 ${out.failed} 个`)
      setKeys("")
      await load()
    } catch (e) {
      toast.error("新增失败", { description: (e as Error).message })
    } finally {
      setBusy(false)
    }
  }

  const remove = async (ids: string[]) => {
    if (!ids.length) return
    setBusy(true)
    try {
      await api.accountDelete(ids)
      toast.success(`已删除 ${ids.length} 个账号`)
      setPicked(new Set())
      await load()
    } catch (e) {
      toast.error("删除失败", { description: (e as Error).message })
    } finally {
      setBusy(false)
    }
  }

  const toggle = async (a: ProviderAccount, enabled: boolean) => {
    try {
      await api.accountUpdate({ id: a.id, enabled })
      setRows((prev) => prev.map((x) => (x.id === a.id ? { ...x, enabled } : x)))
    } catch (e) {
      toast.error("更新失败", { description: (e as Error).message })
    }
  }

  const togglePick = (id: string) => {
    setPicked((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const poolConf = addTo ? pool?.upstreams?.[addTo] : undefined
  const poolStats = addTo ? pool?.stats?.[addTo] : undefined
  const poolTokens = (pool?.tokens ?? []).filter((t) => !addTo || t.slug === addTo)

  const savePool = async (enabled: boolean) => {
    if (!addTo) return
    setPoolBusy(true)
    try {
      const tiers: PoolTier[] = poolTiers.map((t) => ({
        minLimit: Number(t.minLimit) || 0,
        maxLimit: Number(t.maxLimit) || 0,
        metric: t.metric === "remaining" ? "remaining" : "used",
        pct: Number(t.pct) || 0,
      }))
      await api.poolConfig({
        slug: addTo,
        enabled,
        target: Number(poolTarget) || 1,
        metric: poolMetric,
        pct: Number(poolPct) || 0,
        tiers,
      })
      toast.success(enabled ? "备用账号池已开启" : "备用账号池已关闭")
      await loadPool()
    } catch (e) {
      toast.error("保存备用池失败", { description: (e as Error).message })
    } finally {
      setPoolBusy(false)
    }
  }

  const addPoolTokens = async () => {
    if (!addTo || !poolKeys.trim()) return
    setPoolBusy(true)
    try {
      const out = await api.poolAddTokens({ slug: addTo, keys: poolKeys })
      toast.success(`备用 token 已加入 ${out.added} 个`, {
        description: out.duplicates ? `重复跳过 ${out.duplicates} 个` : undefined,
      })
      setPoolKeys("")
      await loadPool()
    } catch (e) {
      toast.error("加入失败", { description: (e as Error).message })
    } finally {
      setPoolBusy(false)
    }
  }

  const deletePoolTokens = async (id: string) => {
    setPoolBusy(true)
    try {
      await api.poolDeleteTokens([id])
      await loadPool()
    } finally {
      setPoolBusy(false)
    }
  }

  const checkPool = async () => {
    setPoolBusy(true)
    try {
      const out = await api.poolCheck()
      const one = out.results?.[0]
      toast.success("已检查", {
        description: one?.error || `健康 ${one?.healthy ?? 0}/${one?.target ?? 0}`,
      })
      await loadPool()
    } catch (e) {
      toast.error("检查失败", { description: (e as Error).message })
    } finally {
      setPoolBusy(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-4xl">
        <DialogHeader>
          <DialogTitle>账号管理{slug ? ` · ${slug}` : " · 全部平台"}</DialogTitle>
          <DialogDescription>
            {slug
              ? `这里只显示 ${slug} 的账号；新增也加到这个平台。`
              : "「全部平台」：表格里带平台列；新增时在下面选加到哪个平台。"}
            账号 token / 额度更新后，平台不会自己重新探测 —— 必须点「重新检查账号」，否则新额度不生效。
          </DialogDescription>
        </DialogHeader>

        {addTo && (
          <div className="space-y-2 rounded-md border p-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-medium">备用账号池（自动补号）</span>
              <span className="text-[11px] text-muted-foreground">加到 {addTo}</span>
              <Switch
                checked={!!poolConf?.enabled}
                onCheckedChange={(v) => void savePool(v)}
                disabled={poolBusy}
                aria-label="开启备用账号池"
              />
              <span className="text-[11px] text-muted-foreground">目标</span>
              <input
                type="number"
                min={1}
                className="h-6 w-16 rounded-sm border border-input bg-background px-1.5 text-[11px] tabular-nums"
                value={poolTarget}
                onChange={(e) => setPoolTarget(e.target.value)}
                aria-label="目标可用账号数"
              />
              <span className="text-[11px] text-muted-foreground">个</span>
              <Button size="sm" variant="outline" onClick={() => void savePool(!!poolConf?.enabled)} disabled={poolBusy}>
                保存设置
              </Button>
              <Button size="sm" variant="secondary" onClick={() => void checkPool()} disabled={poolBusy}>
                立即检查
              </Button>
            </div>
            <div className="flex flex-wrap items-center gap-2 text-[11px]">
              <span className="text-muted-foreground">默认：当</span>
              <select
                className="h-6 rounded-sm border border-input bg-background px-1.5 text-[11px]"
                value={poolMetric}
                onChange={(e) => setPoolMetric(e.target.value === "remaining" ? "remaining" : "used")}
                aria-label="默认阈值口径"
              >
                <option value="used">已用达到</option>
                <option value="remaining">剩余降到</option>
              </select>
              <input
                type="number"
                min={0}
                max={100}
                step={0.1}
                className="h-6 w-16 rounded-sm border border-input bg-background px-1.5 text-[11px] tabular-nums"
                value={poolPct}
                onChange={(e) => setPoolPct(e.target.value)}
                aria-label="默认百分比阈值"
              />
              <span className="text-muted-foreground">% 就补号（0 = 只等抽干）</span>
            </div>
            <div className="space-y-1 rounded-sm border border-dashed p-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[11px] text-muted-foreground">
                  按账号总积分（tokens）设不同阈值；从上到下第一条命中，没匹配到用默认
                </span>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() =>
                    setPoolTiers((prev) => [
                      ...prev,
                      { minLimit: "0", maxLimit: "0", metric: "used", pct: "80" },
                    ])
                  }
                  disabled={poolBusy}
                >
                  添加总积分档位
                </Button>
              </div>
              {!!poolTiers.length && (
                <div className="space-y-1">
                  {poolTiers.map((t, i) => (
                    <div key={i} className="flex flex-wrap items-center gap-2 text-[11px]">
                      <span className="text-muted-foreground">总积分</span>
                      <input
                        type="number"
                        min={0}
                        step={1}
                        className="h-6 w-20 rounded-sm border border-input bg-background px-1.5 text-[11px] tabular-nums"
                        value={t.minLimit}
                        onChange={(e) =>
                          setPoolTiers((prev) =>
                            prev.map((row, idx) => (idx === i ? { ...row, minLimit: e.target.value } : row))
                          )
                        }
                        aria-label={`第 ${i + 1} 条总积分下限`}
                      />
                      <span className="text-muted-foreground">~</span>
                      <input
                        type="number"
                        min={0}
                        step={1}
                        className="h-6 w-20 rounded-sm border border-input bg-background px-1.5 text-[11px] tabular-nums"
                        value={t.maxLimit}
                        onChange={(e) =>
                          setPoolTiers((prev) =>
                            prev.map((row, idx) => (idx === i ? { ...row, maxLimit: e.target.value } : row))
                          )
                        }
                        aria-label={`第 ${i + 1} 条总积分上限`}
                      />
                      <span className="text-muted-foreground">，</span>
                      <select
                        className="h-6 rounded-sm border border-input bg-background px-1.5 text-[11px]"
                        value={t.metric}
                        onChange={(e) =>
                          setPoolTiers((prev) =>
                            prev.map((row, idx) =>
                              idx === i
                                ? { ...row, metric: e.target.value === "remaining" ? "remaining" : "used" }
                                : row
                            )
                          )
                        }
                        aria-label={`第 ${i + 1} 条阈值口径`}
                      >
                        <option value="used">已用达到</option>
                        <option value="remaining">剩余降到</option>
                      </select>
                      <input
                        type="number"
                        min={0}
                        max={100}
                        step={0.1}
                        className="h-6 w-16 rounded-sm border border-input bg-background px-1.5 text-[11px] tabular-nums"
                        value={t.pct}
                        onChange={(e) =>
                          setPoolTiers((prev) =>
                            prev.map((row, idx) => (idx === i ? { ...row, pct: e.target.value } : row))
                          )
                        }
                        aria-label={`第 ${i + 1} 条阈值百分比`}
                      />
                      <span className="text-muted-foreground">% 就补号</span>
                      <button
                        type="button"
                        className="text-[11px] text-muted-foreground hover:text-destructive"
                        onClick={() => setPoolTiers((prev) => prev.filter((_, idx) => idx !== i))}
                      >
                        删除
                      </button>
                    </div>
                  ))}
                  <div className="text-[10px] text-muted-foreground">
                    总积分上下限填相同数字 = 只匹配这个总积分的号；填 0 = 这一侧不设限
                  </div>
                </div>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
              <span>备用 token <b className="text-foreground">{poolTokens.length}</b></span>
              <span>监控 <b className="text-foreground">{poolStats?.monitored?.length ?? 0}</b></span>
              <span>健康 <b className="text-foreground">{poolStats?.healthy ?? 0}</b>/{poolStats?.target ?? poolTarget}</span>
              {poolStats?.checkedAt ? <span>上次检查 {Math.max(0, Math.round((Date.now() / 1000 - poolStats.checkedAt)))}s 前</span> : null}
              {poolStats?.error ? <span className="text-destructive">{poolStats.error}</span> : null}
            </div>
            {!!poolStats?.monitored?.length && (
              <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px]">
                {poolStats.monitored.map((m) => (
                  <span key={m.id} className={m.healthy ? "text-muted-foreground" : "text-destructive"}>
                    {m.name}：{m.remaining === null ? "—" : fmtTokens(m.remaining)}
                    {m.limit ? ` / ${fmtTokens(m.limit)}` : ""}
                    {m.remainingPct !== null && m.remainingPct !== undefined
                      ? `（剩 ${m.remainingPct}% · 已用 ${m.usedPct ?? 0}%）`
                      : ""}
                    {m.metric && m.pct
                      ? ` 阈值 ${m.metric === "remaining" ? "剩余≤" : "已用≥"}${m.pct}%`
                      : ""}
                    {!m.healthy && m.why ? `（${m.why}）` : ""}
                  </span>
                ))}
              </div>
            )}
            <div className="flex items-start gap-2">
              <textarea
                className="min-h-[54px] flex-1 rounded-sm border border-input bg-background px-2 py-1.5 text-[11px]"
                placeholder={`每行一个 ${addTo} 的 key / token，只保存在本机（不进 Git）`}
                value={poolKeys}
                onChange={(e) => setPoolKeys(e.target.value)}
                aria-label="备用 token"
              />
              <Button size="sm" onClick={() => void addPoolTokens()} disabled={poolBusy || !poolKeys.trim()}>
                加入备用池
              </Button>
            </div>
            {!!poolTokens.length && (
              <div className="flex flex-wrap gap-1">
                {poolTokens.map((t) => (
                  <span key={t.id} className="inline-flex items-center gap-1 rounded-sm bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
                    {t.hint}
                    <button
                      type="button"
                      className="text-muted-foreground hover:text-destructive"
                      onClick={() => void deletePoolTokens(t.id)}
                      aria-label={`删除备用 token ${t.hint}`}
                    >
                      ×
                    </button>
                  </span>
                ))}
              </div>
            )}
            <div className="text-[10px] text-muted-foreground">
              只频繁检查监控中的少量账号（usage-windows 一次批量读），不扫全部账号。
              按百分比判断（二选一：已用达到或剩余降到），不依赖平台显示的积分点数；
              不同总积分的账号按档位匹配，没匹配到用默认阈值。低额度时只加新号，旧号不停用。演练模式只检查、不补号。
            </div>
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" onClick={() => void recheck()} disabled={busy}>
            重新检查账号
          </Button>
          <Button
            size="sm"
            variant="secondary"
            onClick={() => void remove([...picked])}
            disabled={busy || picked.size === 0}
          >
            删除选中（{picked.size}）
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={async () => {
              if (!slug) return
              setBusy(true)
              try {
                const out = await api.accountDeleteInvalid(slug)
                toast.success(`已删除失效账号 ${out.deleted} 个`)
                await load()
              } catch (e) {
                toast.error("删除失效账号失败", { description: (e as Error).message })
              } finally {
                setBusy(false)
              }
            }}
            disabled={busy || !slug}
          >
            删除失效账号
          </Button>
          <span className="text-xs text-muted-foreground">共 {rows.length} 个</span>
        </div>

        <div className="min-h-[140px] max-h-[38vh] overflow-auto rounded-md border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-8" />
                <TableHead>账号</TableHead>
                {!slug && <TableHead>平台</TableHead>}
                <TableHead>状态</TableHead>
                <TableHead>剩余</TableHead>
                <TableHead>已用</TableHead>
                <TableHead>启用</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((a) => (
                <TableRow key={a.id}>
                  <TableCell>
                    <input
                      type="checkbox"
                      checked={picked.has(a.id)}
                      onChange={() => togglePick(a.id)}
                      aria-label={`选择 ${a.name}`}
                    />
                  </TableCell>
                  <TableCell className="max-w-[240px] truncate text-xs">{a.name}</TableCell>
                  {!slug && (
                    <TableCell className="text-xs text-muted-foreground">{a.upstreamSlug}</TableCell>
                  )}
                  <TableCell>
                    {a.status && a.status !== "ok" ? (
                      <Badge variant="warning">{a.status}</Badge>
                    ) : a.drained ? (
                      <Badge variant="destructive">
                        已抽干{a.drainedUntilTs ? ` · ${fmtThawAt(a.drainedUntilTs)}` : ""}
                      </Badge>
                    ) : a.cooling ? (
                      <Badge variant="warning">
                        冷却中{a.cooldownUntilTs ? ` · ${fmtThawAt(a.cooldownUntilTs)}` : ""}
                      </Badge>
                    ) : a.status === "ok" ? (
                      <Badge variant="success">正常</Badge>
                    ) : (
                      <Badge variant="warning">{a.status ?? "未知"}</Badge>
                    )}
                  </TableCell>
                  <TableCell
                    className="text-xs tabular-nums"
                    title={
                      a.remaining == null
                        ? "这个账号还没有额度读数（平台没探测到 limit/used）"
                        : `${a.windows} 个额度窗口加起来：剩 ${fmtTokens(a.remaining)} / 共 ${fmtTokens(a.limit ?? 0)}`
                    }
                  >
                    {a.remaining == null ? "—" : fmtTokens(a.remaining)}
                  </TableCell>
                  <TableCell
                    className="text-xs tabular-nums"
                    title="按全部额度窗口算（账号行只有一个窗口，拿它算会偏大）"
                  >
                    {a.usedPct == null ? "—" : `${Number(a.usedPct).toFixed(1)}%`}
                  </TableCell>
                  <TableCell>
                    <Switch checked={a.enabled} onCheckedChange={(v) => void toggle(a, v)} />
                  </TableCell>
                </TableRow>
              ))}
              {rows.length === 0 && (
                <TableRow>
                  <TableCell colSpan={slug ? 6 : 7} className="py-6 text-center text-xs text-muted-foreground">
                    没有账号
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </div>

        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs font-medium">
              批量新增（每行一个 key / access token / refresh token）
            </span>
            {!slug && slugs.length > 1 && (
              <label className="flex items-center gap-1 text-[11px] text-muted-foreground">
                加到
                <select
                  value={addTo}
                  onChange={(e) => setTarget(e.target.value)}
                  className="rounded-sm border border-input bg-background px-1 py-[2px] text-[11px]"
                  aria-label="新增到哪个平台"
                >
                  {slugs.map((s) => (
                    <option key={s} value={s}>{s}</option>
                  ))}
                </select>
              </label>
            )}
            {slug && <span className="text-[11px] text-muted-foreground">加到 {slug}</span>}
            {!slug && slugs.length === 1 && (
              <span className="text-[11px] text-muted-foreground">加到 {addTo}</span>
            )}
          </div>
          <textarea
            value={keys}
            onChange={(e) => setKeys(e.target.value)}
            rows={3}
            placeholder="sk-xxx&#10;sk-yyy"
            className="w-full rounded-md border bg-background p-2 font-mono text-xs outline-none focus-visible:ring-1 focus-visible:ring-ring"
          />
          <Button size="sm" onClick={() => void add()} disabled={busy || !keys.trim() || !addTo}>
            新增账号
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  )
}
