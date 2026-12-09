/**
 * 每个账户的明细。
 *
 * 状态条上的钱包（收益 / 余额）、账号数、剩余积分、周期收入**都是这张表的合计** ——
 * 点一下那几个数就弹这里，方便对账（多把 key / 多个平台账号时尤其需要）。
 */
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { fmtFixed, fmtTokens, fmtUsd } from "@/lib/utils"
import type { PerAccount, Status } from "@/types"

function num(v: number | null | undefined): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null
}

/** 合计：有读数才算；一个都没有就是 null（`—`，不拿 0 冒充）。 */
function sum(vs: (number | null | undefined)[]): number | null {
  const got = vs.map(num).filter((v): v is number => v !== null)
  return got.length ? got.reduce((a, b) => a + b, 0) : null
}

export function AccountBreakdown({
  open,
  onOpenChange,
  accounts = [],
  status,
}: {
  open: boolean
  onOpenChange: (v: boolean) => void
  accounts?: PerAccount[]
  /** 用来和合计对账（状态条上的总量就是从同一份数据加的） */
  status?: Status | null
}) {
  const earnings = sum(accounts.map((a) => a.earnings))
  const balance = sum(accounts.map((a) => a.balance))
  const remaining = sum(accounts.map((a) => a.remaining))
  const limit = sum(accounts.map((a) => a.limit))
  const total = accounts.reduce((s, a) => s + Number(a.accounts?.total ?? 0), 0)
  const onsale = accounts.reduce((s, a) => s + Number(a.accounts?.onsale ?? 0), 0)
  const valid = accounts.reduce((s, a) => s + Number(a.accounts?.valid ?? 0), 0)
  const drained = accounts.reduce((s, a) => s + Number(a.accounts?.drained ?? 0), 0)
  const rates = accounts.map((a) => num(a.income?.perSecond))
  const perSecond = sum(rates)
  const online = accounts.length

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-4xl">
        <DialogHeader>
          <DialogTitle>每个账户 · {online} 个</DialogTitle>
          <DialogDescription>
            状态条上的余额、账号、积分、周期收入都是下面这些行的合计；没读数显示 `—`，不当 0。
          </DialogDescription>
        </DialogHeader>

        <div className="max-h-[52vh] overflow-auto rounded-md border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>账户</TableHead>
                <TableHead>收益 / 余额</TableHead>
                <TableHead>周期收入</TableHead>
                <TableHead>账号</TableHead>
                <TableHead>剩余积分</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {accounts.map((a) => {
                const acc = a.accounts ?? {}
                const rate = num(a.income?.perSecond)
                return (
                  <TableRow key={a.id || a.masked}>
                    <TableCell className="num text-[11px]">{a.masked || a.id || "主账号"}</TableCell>
                    <TableCell className="num text-[11px]">
                      ${a.earnings === null ? "—" : fmtFixed(a.earnings, 4)}
                      <span className="text-muted-foreground">
                        {" "}/ ${a.balance === null ? "—" : fmtFixed(a.balance, 4)}
                      </span>
                    </TableCell>
                    <TableCell className="num text-[11px]" title={rate === null ? "还没攒够两笔可比读数" : undefined}>
                      {rate === null ? "—" : `$${fmtFixed(rate * 3600, 4)}/时`}
                    </TableCell>
                    <TableCell className="num text-[11px]">
                      {acc.total ?? 0}
                      <span className="text-muted-foreground">
                        {" "}（在售 {acc.onsale ?? 0} · 有效 {acc.valid ?? 0} · 耗尽 {acc.drained ?? 0}）
                      </span>
                    </TableCell>
                    <TableCell
                      className="num text-[11px]"
                      title={
                        a.limit
                          ? `全部额度窗口加起来：剩 ${fmtTokens(a.remaining ?? 0)} / 共 ${fmtTokens(a.limit)}`
                          : "这个账号还没有额度读数"
                      }
                    >
                      {a.remaining == null ? "—" : fmtTokens(a.remaining)}
                      {a.pct != null && <span className="text-muted-foreground"> · {a.pct}%</span>}
                    </TableCell>
                  </TableRow>
                )
              })}
              {accounts.length === 0 && (
                <TableRow>
                  <TableCell colSpan={5} className="py-6 text-center text-xs text-muted-foreground">
                    还没读到账户数据（等一拍）
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </div>

        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-border pt-2 text-[11px]">
          <span className="font-medium">合计</span>
          <span className="num">
            收益 ${earnings === null ? "—" : fmtFixed(earnings, 4)}
            <span className="text-muted-foreground"> / 余额 ${balance === null ? "—" : fmtFixed(balance, 4)}</span>
          </span>
          <span className="num">
            收入 {perSecond === null ? "—" : `$${fmtFixed(perSecond * 3600, 4)}/时`}
          </span>
          <span className="num">
            账号 {total}（在售 {onsale} · 有效 {valid} · 耗尽 {drained}）
          </span>
          <span className="num">
            剩余积分 {remaining === null ? "—" : fmtTokens(remaining)}
            {limit ? <span className="text-muted-foreground"> / {fmtTokens(limit)}</span> : null}
          </span>
          {status?.income?.perSecond != null && perSecond != null && (
            <span className="text-muted-foreground" title="状态条上的周期收入与这里合计是同一份读数">
              = 状态条
            </span>
          )}
        </div>
      </DialogContent>
    </Dialog>
  )
}
