import { useCallback, useEffect, useState } from "react"
import { toast } from "sonner"
import { api, type ProviderAccount } from "@/lib/api"
import { fmtTokens } from "@/lib/utils"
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
  /** 新增到哪个平台：选了平台就用它，否则用下拉框选 */
  const [target, setTarget] = useState(slug || slugs[0] || "")
  /** 新增到哪个平台账号（多把 key 时才有）："" = 主账号 */
  const [acct, setAcct] = useState("")
  const addTo = slug || target || slugs[0] || ""

  const slugKey = slugs.join(",")
  useEffect(() => {
    if (slug) setTarget(slug)
    else if (!target) setTarget(slugs[0] || "")
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug, slugKey])

  /** 平台账号（多把 key）：从账号行里认出来，>1 才显示 */
  const accts = Array.from(new Set(rows.map((r) => r.acct).filter(Boolean))) as string[]
  const multi = accts.length > 1

  const load = useCallback(async () => {
    try {
      const data = await api.accounts(slug || "")
      setRows(data.accounts)
    } catch (e) {
      toast.error("读取账号失败", { description: (e as Error).message })
    }
  }, [slug])

  useEffect(() => {
    if (open) void load()
  }, [open, load])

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
      const out = await api.accountAdd({ slug: addTo, keys, acct: acct || undefined })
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

        <div className="max-h-[46vh] overflow-auto rounded-md border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-8" />
                <TableHead>账号</TableHead>
                {!slug && <TableHead>平台</TableHead>}
                {multi && <TableHead>账户</TableHead>}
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
                  {multi && (
                    <TableCell className="num text-[10px] text-muted-foreground">{a.acct || "—"}</TableCell>
                  )}
                  <TableCell>
                    {a.drained ? (
                      <Badge variant="destructive">已抽干</Badge>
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
                  <TableCell colSpan={(slug ? 6 : 7) + (multi ? 1 : 0)} className="py-6 text-center text-xs text-muted-foreground">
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
            {multi && (
              <label className="flex items-center gap-1 text-[11px] text-muted-foreground">
                账户
                <select
                  value={acct}
                  onChange={(e) => setAcct(e.target.value)}
                  className="rounded-sm border border-input bg-background px-1 py-[2px] text-[11px]"
                  aria-label="新增到哪个账户"
                >
                  <option value="">主账号</option>
                  {accts.map((a) => (
                    <option key={a} value={a}>{a}</option>
                  ))}
                </select>
              </label>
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
