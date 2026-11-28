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
