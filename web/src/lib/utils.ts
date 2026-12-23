import { clsx, type ClassValue } from "clsx"
import { twMerge } from "tailwind-merge"

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

const DASH = "—"

/** 价格：最多 6 位小数，去掉多余的 0 */
export function fmtPrice(v: number | null | undefined, digits = 6): string {
  if (v === null || v === undefined || Number.isNaN(v)) return DASH
  const s = v.toFixed(digits).replace(/0+$/, "").replace(/\.$/, "")
  return s === "" ? "0" : s
}

/**
 * 积分（tokens）按中文习惯缩写：33044 -> `3.3万`，1.2e8 -> `1.20亿`。
 *
 * null / NaN 显示 `—`（"没有读数" ≠ 0：平台没探测过额度时不能当 0 算）。
 */
export function fmtTokens(n: number | null | undefined): string {
  if (n === null || n === undefined || !Number.isFinite(Number(n))) return "—"
  const v = Number(n)
  if (Math.abs(v) >= 1e8) return `${(v / 1e8).toFixed(2)}亿`
  if (Math.abs(v) >= 1e4) return `${(v / 1e4).toFixed(1)}万`
  return Math.round(v).toLocaleString("zh-CN")
}

export function fmtPct(v: number | null | undefined, digits = 1): string {
  if (v === null || v === undefined || Number.isNaN(v)) return DASH
  return `${v.toFixed(digits)}%`
}

/**
 * 挂单价 -> 折扣百分比。
 * 平台的唯一旋钮是 pctOff，所以界面上**折扣才是主角**，价格只是辅助信息。
 */
export function pctOffOf(
  price: number | null | undefined,
  official: number | null | undefined
): number | null {
  if (price === null || price === undefined || !official || official <= 0) return null
  return 100 * (1 - price / official)
}

/**
 * 钱：平台的金额是字符串（"93.617781"），最多 6 位小数，去掉多余的 0，至少留 2 位。
 * 收入 / 待结 / 余额都用它，口径统一。
 */
/**
 * 固定小数位（**不裁尾零**）：7.5 -> `7.50`、0.0025 -> `0.002500`。
 *
 * 为什么要它：`fmtUsd` 会把尾零裁掉，于是同一个数字在不同时刻长度不一样
 * （`7.5` / `7.55` / `7.5501`），状态条上后面那些元素就跟着左右跳。
 * 数字要"滚动"的时候尤其明显 —— 每一帧宽度都可能变。定点 + 等宽数字 = 不跳。
 */
export function fmtFixed(v: number | null | undefined, dp = 2): string {
  const n = typeof v === "string" ? Number(v) : v
  if (n === null || n === undefined || !Number.isFinite(n)) return DASH
  return n.toFixed(dp)
}

export function fmtUsd(v: string | number | null | undefined, maxDp = 6): string {
  const n = typeof v === "string" ? Number(v) : v
  if (n === null || n === undefined || !Number.isFinite(n)) return DASH
  let s = n.toFixed(maxDp).replace(/0+$/, "")
  if (s.endsWith(".")) s += "00"
  else if (/\.\d$/.test(s)) s += "0"
  return s
}

/** 折扣 -> 挂单价（官方价 × (1 - pctOff/100)） */
export function priceOf(official: number | null | undefined, pctOff: number | null | undefined): number | null {
  if (!official || pctOff === null || pctOff === undefined) return null
  return official * (1 - pctOff / 100)
}

/** 相对时间：「刚刚 / 12 秒前 / 4 分 30 秒前 / 3 小时前」—— 全站只用这一种说法 */
export function timeAgo(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return DASH
  const s = Math.max(0, Math.round(seconds))
  if (s < 5) return "刚刚"
  if (s < 60) return `${s} 秒前`
  if (s < 3600) return `${Math.floor(s / 60)} 分 ${s % 60} 秒前`
  return `${Math.floor(s / 3600)} 小时前`
}

export function fmtTime(ts: number | string | null | undefined): string {
  if (!ts) return DASH
  const d = typeof ts === "number" ? new Date(ts * 1000) : new Date(ts)
  return d.toLocaleTimeString("zh-CN", { hour12: false })
}

/** 解冻时间：当天只写 HH:mm，跨天带月-日；已过期写「即将解冻」。 */
export function fmtThawAt(ts: number | null | undefined): string {
  if (!ts) return ""
  const d = new Date(ts * 1000)
  if (Number.isNaN(d.getTime())) return ""
  const now = new Date()
  if (d.getTime() <= now.getTime()) return "即将解冻"
  const hh = String(d.getHours()).padStart(2, "0")
  const mm = String(d.getMinutes()).padStart(2, "0")
  if (d.toDateString() === now.toDateString()) return `${hh}:${mm} 解冻`
  return `${d.getMonth() + 1}-${d.getDate()} ${hh}:${mm} 解冻`
}

/**
 * 一条日志是不是属于这个平台（`prefix` 为空 = 全部平台，全部保留）。
 *
 * 判据只认**结构化标记**，不猜自然语言 —— 猜错了会把人误导得更狠：
 *   1. 决策 / 告警行带 `model`（`前缀/upstreamModelId`）-> 看前缀；
 *   2. 引擎按上游打的那几行以 `[slug] ` 开头 -> 看 slug；
 *   3. 句子里出现 `前缀/模型名`（例如 "cbcn/kimi-k3: 冷却中…"）-> 只看**已知前缀**的
 *      那种 token（`60/60`、`1/2` 这种数字不会被误判成模型）；
 *   4. 都没有的是**全局行**（启动 / 成交流水 / 限速 / 策略汇总）—— 和平台无关，保留。
 *      否则切到某个平台之后，连"跑了一轮"都看不见。
 */
export function logMatchesPlatform(
  line: Record<string, unknown>,
  prefix: string,
  slug: string,
  prefixes: string[] = []
): boolean {
  if (!prefix && !slug) return true

  const model = typeof line.model === "string" ? line.model : ""
  if (model && prefix) return model.startsWith(prefix + "/")

  const text = typeof line.msg === "string" ? line.msg : ""
  const tag = text.match(/^\s*\[([^\]]+)\]/)
  if (tag) return !!slug && tag[1].trim() === slug

  const known = prefixes.filter(Boolean)
  const tokens = text.match(/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.:+~-]+/g) || []
  const modelTokens = tokens.filter((t) => known.some((p) => t.startsWith(p + "/")))
  if (modelTokens.length && prefix) {
    return modelTokens.some((t) => t.startsWith(prefix + "/"))
  }
  return true
}
